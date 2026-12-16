"""Workload Identity support for the `garden` module.

Shoots may reference a `CredentialsBinding` that points to a `WorkloadIdentity` instead of a `Secret`. In that case
there are no static cloud provider credentials to read. Instead, a short-lived JWT is requested from the Gardener API
server (`TokenRequest` subresource of the `WorkloadIdentity`) and exchanged with the cloud provider for (equally
short-lived) cloud credentials, see https://github.com/gardener/gardener/blob/master/docs/usage/shoot/shoot-workload-identity.md.

Simulations may run longer than any of these credentials are valid (e.g. a network failure simulation must still be
able to roll back after `duration` seconds), therefore no static credentials are derived here. Instead, the cloud
provider SDKs receive *refreshable* credential objects that request a fresh Gardener token whenever they need to
renew their cloud credentials. Tokens and credentials are kept in memory only.

Note: requesting tokens requires the `create` permission on the `workloadidentities/token` subresource in the namespace
of the `WorkloadIdentity` (as referenced by the `CredentialsBinding`, which is not necessarily the project namespace).
Gardener intentionally does *not* grant it to project members by default, so it must be granted explicitly.
"""

import json
from typing import Callable, Dict, Tuple
from urllib.parse import urlparse

from box import Box
from kubernetes.client.exceptions import ApiException

from chaosgarden.k8s.api.cluster import API, Cluster

WORKLOAD_IDENTITY_API_GROUP = 'security.gardener.cloud'
WORKLOAD_IDENTITY_API_VERSION = 'v1alpha1'
WORKLOAD_IDENTITY_SUPPORTED_CLOUD_PROVIDERS = ['aws', 'azure', 'gcp'] # as supported by Gardener provider extensions
GCP_DEFAULT_UNIVERSE_DOMAIN = 'googleapis.com'
GCP_ALLOWED_UNIVERSE_DOMAINS = [GCP_DEFAULT_UNIVERSE_DOMAIN] # must not be derived from the (user-editable) credentials config
GCP_CLOUD_PLATFORM_SCOPE = 'https://www.googleapis.com/auth/cloud-platform'
AWS_ROLE_SESSION_NAME = 'chaosgarden'


class WorkloadIdentityTokenSource():
    """Callable that requests a fresh token for a `WorkloadIdentity` from the Gardener API server on every invocation."""

    def __init__(self, garden: Cluster, namespace: str, name: str):
        self._garden = garden
        self._namespace = namespace
        self._name = name

    def __call__(self) -> str:
        # note: `spec.expirationSeconds` defaults to 1h; `spec.contextObject` is honoured for gardenlets only
        body = {'apiVersion': f'{WORKLOAD_IDENTITY_API_GROUP}/{WORKLOAD_IDENTITY_API_VERSION}', 'kind': 'TokenRequest', 'spec': {}}
        try:
            response = self._garden.client(API.Plain).post(
                f'/apis/{WORKLOAD_IDENTITY_API_GROUP}/{WORKLOAD_IDENTITY_API_VERSION}/namespaces/{self._namespace}/workloadidentities/{self._name}/token',
                json.dumps(body))
        except ApiException as e:
            if e.status == 403:
                raise PermissionError(
                    f'Not allowed to request a token for WorkloadIdentity {self._namespace}/{self._name}. Requesting '
                    f'Workload Identity tokens requires the `create` permission on the `workloadidentities/token` '
                    f'subresource in the namespace of the WorkloadIdentity ({self._namespace}), which Gardener does '
                    f'not grant to project members by default. Ask your Gardener landscape operator to grant it or use '
                    f'the cloud provider-specific modules (e.g. chaosgarden.aws, chaosgarden.gcp, chaosgarden.azure) '
                    f'directly with explicit credentials instead.') from None
            raise
        token = (response or {}).get('status', {}).get('token')
        if not token:
            raise RuntimeError(f'Gardener API server returned no token for WorkloadIdentity {self._namespace}/{self._name}!')
        return token


def get_workload_identity(garden: Cluster, namespace: str, name: str) -> Box:
    return Box(garden.client(API.CustomResources).get_namespaced_custom_object(
        name = name, namespace = namespace, group = WORKLOAD_IDENTITY_API_GROUP, version = WORKLOAD_IDENTITY_API_VERSION, plural = 'workloadidentities'))

def resolve_workload_identity_credentials(
        cloud_provider: str,
        workload_identity: Box,
        token_source: Callable[[], str],
        region: str = None,
        azure_cloud: str = None) -> Tuple[Dict, Dict]:
    """Return `(configuration, secrets)` with refreshable credentials for the given cloud provider.

    The returned dicts only contain the credential-related entries, the caller adds everything else (filters, region,
    resource group, etc.)."""
    target_system = workload_identity.get('spec', {}).get('targetSystem', {})
    target_type = target_system.get('type')
    if target_type != cloud_provider:
        raise ValueError(f'WorkloadIdentity {workload_identity.metadata.namespace}/{workload_identity.metadata.name} targets system type {target_type}, but shoot uses cloud provider {cloud_provider}!')
    provider_config = Box(target_system.get('providerConfig') or {})
    if cloud_provider == 'aws':
        return _resolve_aws(provider_config, token_source, region)
    elif cloud_provider == 'azure':
        return _resolve_azure(provider_config, token_source, azure_cloud)
    elif cloud_provider == 'gcp':
        return _resolve_gcp(provider_config, token_source)
    else:
        raise ValueError(f'Workload Identity is not supported for cloud provider {cloud_provider} (supported are {", ".join(WORKLOAD_IDENTITY_SUPPORTED_CLOUD_PROVIDERS)})!')

def _require(provider_config: Box, key: str, cloud_provider: str):
    value = provider_config.get(key)
    if not value:
        raise ValueError(f'Field `{key}` missing in {cloud_provider} WorkloadIdentity provider config!')
    return value


#######
# AWS #
#######

def _resolve_aws(provider_config: Box, token_source: Callable[[], str], region: str) -> Tuple[Dict, Dict]:
    # note: `AssumeRoleWithWebIdentityCredentialFetcher`, `CredentialProvider`, `CredentialResolver`, and
    # `DeferredRefreshableCredentials` are not part of botocore's documented public API (but stable for years and what
    # botocore itself uses for `AWS_WEB_IDENTITY_TOKEN_FILE`); the behaviour is therefore covered by tests against a
    # local fake STS/EC2 endpoint, which will catch breaking changes in new botocore versions
    import boto3
    import botocore.session
    from botocore.credentials import (AssumeRoleWithWebIdentityCredentialFetcher,
                                      CredentialProvider, CredentialResolver,
                                      DeferredRefreshableCredentials)

    role_arn = _require(provider_config, 'roleARN', 'aws')

    # separate session for STS (unsigned `AssumeRoleWithWebIdentity` calls) to keep it independent of the credentials it produces
    sts_session = botocore.session.Session()
    sts_session.set_config_variable('sts_regional_endpoints', 'regional') # default only in newer botocore versions (older ones use the global endpoint)
    if region:
        sts_session.set_config_variable('region', region)
    fetcher = AssumeRoleWithWebIdentityCredentialFetcher(
        client_creator            = sts_session.create_client,
        web_identity_token_loader = token_source, # called whenever credentials need to be (re-)fetched
        role_arn                  = role_arn,
        extra_args                = {'RoleSessionName': AWS_ROLE_SESSION_NAME})

    class _GardenerWorkloadIdentityProvider(CredentialProvider):
        METHOD = 'assume-role-with-web-identity'
        CANONICAL_NAME = 'gardener-workload-identity'
        def load(self):
            return DeferredRefreshableCredentials(method = self.METHOD, refresh_using = fetcher.fetch_credentials)

    # session that only knows our provider (no fallback to environment, profiles, instance metadata, etc.)
    botocore_session = botocore.session.Session()
    botocore_session.register_component('credential_provider', CredentialResolver(providers = [_GardenerWorkloadIdentityProvider()]))
    return {}, {'aws_session': boto3.Session(botocore_session = botocore_session, region_name = region)}


#########
# Azure #
#########

def _resolve_azure(provider_config: Box, token_source: Callable[[], str], azure_cloud: str) -> Tuple[Dict, Dict]:
    from azure.identity import ClientAssertionCredential
    from chaosazure.common.cloud import get_or_raise

    client_id       = _require(provider_config, 'clientID', 'azure')
    tenant_id       = _require(provider_config, 'tenantID', 'azure')
    subscription_id = _require(provider_config, 'subscriptionID', 'azure')
    cloud           = azure_cloud or 'AZURE_PUBLIC_CLOUD'
    authority       = urlparse(get_or_raise(cloud).endpoints.active_directory).netloc
    credential = ClientAssertionCredential(
        tenant_id = tenant_id,
        client_id = client_id,
        func      = token_source, # called whenever a new access token is acquired
        authority = authority)
    return {'azure_subscription_id': subscription_id}, {'azure_cloud': cloud, 'credential': credential}


#######
# GCP #
#######

def _validate_gcp_url(url: str, field: str, allowed_hosts):
    # the credentials config is user-controlled (any project member may edit the `WorkloadIdentity`), so make sure the
    # Gardener-issued token is only ever sent to Google endpoints, see also the security note on
    # `google.auth.identity_pool.Credentials.from_info`
    error = ValueError(f'Field `credentialsConfig.{field}` in gcp WorkloadIdentity provider config must be an https URL with host {" or ".join(allowed_hosts)} on the default port (was {url})!')
    parsed = urlparse(url)
    try:
        port = parsed.port
    except ValueError: # invalid port
        raise error from None
    if parsed.scheme != 'https' or parsed.hostname not in allowed_hosts or port not in (None, 443) or parsed.username or parsed.password:
        raise error

def _resolve_gcp(provider_config: Box, token_source: Callable[[], str]) -> Tuple[Dict, Dict]:
    from google.auth import identity_pool

    project_id = _require(provider_config, 'projectID', 'gcp')
    credentials_config = dict(_require(provider_config, 'credentialsConfig', 'gcp'))
    if credentials_config.get('type') != 'external_account':
        raise ValueError(f'Field `credentialsConfig.type` in gcp WorkloadIdentity provider config must be `external_account` (was {credentials_config.get("type")})!')
    universe_domain = credentials_config.get('universe_domain', GCP_DEFAULT_UNIVERSE_DOMAIN)
    if universe_domain not in GCP_ALLOWED_UNIVERSE_DOMAINS:
        # the allowed endpoint hosts below are derived from the universe domain, so it must not be taken from the
        # (user-editable) credentials config unchecked, otherwise the endpoint validation could be bypassed
        raise ValueError(f'Field `credentialsConfig.universe_domain` in gcp WorkloadIdentity provider config must be one of {", ".join(GCP_ALLOWED_UNIVERSE_DOMAINS)} (was {universe_domain})!')
    _validate_gcp_url(credentials_config.get('token_url', f'https://sts.{universe_domain}/v1/token'), 'token_url', [f'sts.{universe_domain}'])
    if 'service_account_impersonation_url' in credentials_config:
        _validate_gcp_url(credentials_config['service_account_impersonation_url'], 'service_account_impersonation_url', [f'iamcredentials.{universe_domain}'])
    if 'token_info_url' in credentials_config:
        _validate_gcp_url(credentials_config['token_info_url'], 'token_info_url', [f'sts.{universe_domain}'])
    credentials_config.pop('credential_source', None) # not used, we supply the subject token ourselves

    class _GardenerSubjectTokenSupplier(identity_pool.SubjectTokenSupplier):
        def get_subject_token(self, context, request):
            return token_source() # called whenever the access token is refreshed

    # note: the supplier is passed as part of the info (not as keyword argument), because older google-auth versions
    # override the keyword argument with `info.get('subject_token_supplier')` in `from_info`
    credentials_config['subject_token_supplier'] = _GardenerSubjectTokenSupplier()
    credentials = identity_pool.Credentials.from_info(credentials_config, scopes = [GCP_CLOUD_PLATFORM_SCOPE])
    return {}, {'credentials': credentials, 'project_id': project_id}
