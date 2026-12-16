"""Tests for Workload Identity support in the `garden` module and the related cloud provider client hooks.

Run with `python -m pytest test` from the repository root (requires `pytest`). No cloud provider or Gardener access is required: the
Gardener API is faked and cloud provider endpoints are either served locally (AWS) or intercepted (Azure, GCP).
"""

import base64
import json
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from box import Box
from kubernetes.client.exceptions import ApiException

import chaosgarden.garden.actions as garden_actions
from chaosgarden.garden.workload_identity import (
    WorkloadIdentityTokenSource, resolve_workload_identity_credentials)
from chaosgarden.k8s.api.cluster import API

PROJECT_NAMESPACE = 'garden-myproj'
TECHNICAL_ID = 'shoot--myproj--myshoot'


#########
# Fakes #
#########

class FakeTokenSource():
    def __init__(self):
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return f'gardener-jwt-{self.calls}'


class FakePlainClient():
    def __init__(self, garden):
        self._garden = garden

    def post(self, resource_path, body):
        self._garden.posts.append((resource_path, json.loads(body)))
        if self._garden.token_error is not None:
            raise self._garden.token_error
        return {'status': {'token': f'gardener-jwt-{len(self._garden.posts)}'}}


class FakeCustomObjectsClient():
    def __init__(self, garden):
        self._garden = garden

    def get_cluster_custom_object(self, name, group, version, plural):
        return self._garden.objects[(plural, None, name)]

    def get_namespaced_custom_object(self, name, namespace, group, version, plural):
        self._garden.reads.append((plural, namespace, name))
        return self._garden.objects[(plural, namespace, name)]


class FakeCoreV1Client():
    def __init__(self, garden):
        self._garden = garden

    def read_namespaced_secret(self, name, namespace):
        self._garden.reads.append(('secrets', namespace, name))
        return SimpleNamespace(data = self._garden.secrets[(namespace, name)])


class FakeGarden():
    def __init__(self, objects = None, secrets = None, token_error = None):
        self.objects = objects or {}
        self.secrets = secrets or {}
        self.token_error = token_error
        self.posts = []
        self.reads = []

    def client(self, api = API.Raw):
        if api == API.Plain:
            return FakePlainClient(self)
        if api == API.CustomResources:
            return FakeCustomObjectsClient(self)
        if api == API.CoreV1:
            return FakeCoreV1Client(self)
        raise ValueError(api)


def make_workload_identity(target_type, provider_config, name = 'infra', namespace = PROJECT_NAMESPACE):
    return {
        'apiVersion': 'security.gardener.cloud/v1alpha1',
        'kind': 'WorkloadIdentity',
        'metadata': {'name': name, 'namespace': namespace},
        'spec': {
            'audiences': ['my-audience'],
            'targetSystem': {'type': target_type, 'providerConfig': provider_config}},
        'status': {'sub': f'gardener.cloud:workloadidentity:{namespace}:{name}:0000'}}

AWS_PROVIDER_CONFIG = {
    'apiVersion': 'aws.provider.extensions.gardener.cloud/v1alpha1',
    'kind': 'WorkloadIdentityConfig',
    'roleARN': 'arn:aws:iam::123456789012:role/gardener-workload-identity'}

AZURE_PROVIDER_CONFIG = {
    'apiVersion': 'azure.provider.extensions.gardener.cloud/v1alpha1',
    'kind': 'WorkloadIdentityConfig',
    'clientID': '00000000-0000-0000-0000-000000000001',
    'tenantID': '00000000-0000-0000-0000-000000000002',
    'subscriptionID': '00000000-0000-0000-0000-000000000003'}

GCP_PROVIDER_CONFIG = {
    'apiVersion': 'gcp.provider.extensions.gardener.cloud/v1alpha1',
    'kind': 'WorkloadIdentityConfig',
    'projectID': 'my-gcp-project',
    'credentialsConfig': {
        'universe_domain': 'googleapis.com',
        'type': 'external_account',
        'audience': '//iam.googleapis.com/projects/1/locations/global/workloadIdentityPools/pool/providers/gardener',
        'subject_token_type': 'urn:ietf:params:oauth:token-type:jwt',
        'service_account_impersonation_url': 'https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/sa@my-gcp-project.iam.gserviceaccount.com:generateAccessToken',
        'token_url': 'https://sts.googleapis.com/v1/token'}}

def make_garden(provider_type, credentials_ref_kind = 'WorkloadIdentity', provider_config = None, token_error = None, use_secret_binding = False):
    shoot = {
        'metadata': {'name': 'myshoot', 'namespace': PROJECT_NAMESPACE},
        'spec': {
            'cloudProfile': {'kind': 'CloudProfile', 'name': provider_type},
            'region': 'eu-west-1' if provider_type == 'aws' else 'westeurope' if provider_type == 'azure' else 'europe-west1',
            'provider': {'type': provider_type, 'workers': [{'name': 'w', 'zones': ['zone-a', 'zone-b']}]}},
        'status': {'technicalID': TECHNICAL_ID}}
    objects = {
        ('projects', None, 'myproj'): {'metadata': {'name': 'myproj'}, 'spec': {'namespace': PROJECT_NAMESPACE}},
        ('shoots', PROJECT_NAMESPACE, 'myshoot'): shoot,
        ('cloudprofiles', None, provider_type): {'metadata': {'name': provider_type}, 'spec': {}}}
    secrets = {}
    if use_secret_binding:
        shoot['spec']['secretBindingName'] = 'infra'
        objects[('secretbindings', PROJECT_NAMESPACE, 'infra')] = {'secretRef': {'name': 'infra', 'namespace': PROJECT_NAMESPACE}}
        secrets[(PROJECT_NAMESPACE, 'infra')] = {
            'accessKeyID': base64.b64encode(b'AKIASTATIC').decode(),
            'secretAccessKey': base64.b64encode(b'static-secret').decode()}
    else:
        shoot['spec']['credentialsBindingName'] = 'infra'
        objects[('credentialsbindings', PROJECT_NAMESPACE, 'infra')] = {
            'credentialsRef': {'apiVersion': 'security.gardener.cloud/v1alpha1', 'kind': credentials_ref_kind, 'name': 'infra', 'namespace': PROJECT_NAMESPACE},
            'provider': {'type': provider_type}}
        if credentials_ref_kind == 'WorkloadIdentity':
            objects[('workloadidentities', PROJECT_NAMESPACE, 'infra')] = make_workload_identity(provider_type, provider_config)
        else:
            secrets[(PROJECT_NAMESPACE, 'infra')] = {
                'accessKeyID': base64.b64encode(b'AKIASTATIC').decode(),
                'secretAccessKey': base64.b64encode(b'static-secret').decode()}
    return FakeGarden(objects = objects, secrets = secrets, token_error = token_error)

@pytest.fixture
def patch_garden(monkeypatch):
    def _patch(garden):
        monkeypatch.setattr(garden_actions, 'Cluster', lambda name, authenticator: garden)
        monkeypatch.setattr(garden_actions, 'to_authenticator', lambda secrets: None)
        return garden
    return _patch

def resolve(simulation_name, zone = 0, configuration = None):
    # `resolve_cloud_provider_simulation` derives the target simulation from its caller's name, so call it through a
    # function with the respective name
    configuration = {'garden_project': 'myproj', 'garden_shoot': 'myshoot', **(configuration or {})}
    caller = {}
    exec(f'def {simulation_name}(zone, configuration):\n    return resolve(zone, configuration, None)', {'resolve': garden_actions.resolve_cloud_provider_simulation}, caller)
    return caller[simulation_name](zone, configuration)


###############################
# Gardener token source tests #
###############################

def test_token_source_requests_token_from_workload_identity_subresource():
    garden = FakeGarden()
    source = WorkloadIdentityTokenSource(garden, PROJECT_NAMESPACE, 'infra')

    assert source() == 'gardener-jwt-1'
    assert source() == 'gardener-jwt-2' # every call requests a fresh token

    path, body = garden.posts[0]
    assert path == f'/apis/security.gardener.cloud/v1alpha1/namespaces/{PROJECT_NAMESPACE}/workloadidentities/infra/token'
    assert body == {'apiVersion': 'security.gardener.cloud/v1alpha1', 'kind': 'TokenRequest', 'spec': {}}

def test_token_source_explains_missing_permission():
    garden = FakeGarden(token_error = ApiException(status = 403, reason = 'Forbidden'))
    with pytest.raises(PermissionError, match = r'`create` permission on the `workloadidentities/token` subresource in the namespace of the WorkloadIdentity \(other-ns\)'):
        WorkloadIdentityTokenSource(garden, 'other-ns', 'infra')()

def test_token_source_propagates_other_api_errors():
    garden = FakeGarden(token_error = ApiException(status = 404, reason = 'Not Found'))
    with pytest.raises(ApiException):
        WorkloadIdentityTokenSource(garden, PROJECT_NAMESPACE, 'infra')()

def test_token_source_fails_on_empty_token():
    garden = FakeGarden()
    garden.client = lambda api: SimpleNamespace(post = lambda path, body: {'status': {}})
    with pytest.raises(RuntimeError, match = 'no token'):
        WorkloadIdentityTokenSource(garden, PROJECT_NAMESPACE, 'infra')()



#######################################
# Provider credential resolving tests #
#######################################

def test_resolve_rejects_target_system_mismatch():
    with pytest.raises(ValueError, match = 'targets system type gcp'):
        resolve_workload_identity_credentials('aws', Box(make_workload_identity('gcp', GCP_PROVIDER_CONFIG)), FakeTokenSource())

def test_resolve_rejects_unsupported_provider():
    with pytest.raises(ValueError, match = 'not supported for cloud provider openstack'):
        resolve_workload_identity_credentials('openstack', Box(make_workload_identity('openstack', {})), FakeTokenSource())

def test_aws_uses_regional_sts_endpoint(monkeypatch):
    # botocore versions before the default changed would otherwise send the token exchange to the global endpoint
    import botocore.session
    monkeypatch.delenv('AWS_ENDPOINT_URL_STS', raising = False)
    monkeypatch.delenv('AWS_STS_REGIONAL_ENDPOINTS', raising = False)
    sts_clients = []
    original = botocore.session.Session.create_client
    def create_client(self, service_name, *args, **kwargs):
        client = original(self, service_name, *args, **kwargs)
        if service_name == 'sts':
            sts_clients.append(client)
            raise RuntimeError('stop before sending')
        return client
    monkeypatch.setattr(botocore.session.Session, 'create_client', create_client)
    _, secrets = resolve_workload_identity_credentials('aws', Box(make_workload_identity('aws', AWS_PROVIDER_CONFIG)), FakeTokenSource(), region = 'eu-west-1')
    with pytest.raises(RuntimeError, match = 'stop before sending'):
        secrets['aws_session'].get_credentials().get_frozen_credentials()
    assert sts_clients[0].meta.endpoint_url == 'https://sts.eu-west-1.amazonaws.com'

@pytest.mark.parametrize('provider, config, missing', [
    ('aws', {}, 'roleARN'),
    ('azure', {k: v for k, v in AZURE_PROVIDER_CONFIG.items() if k != 'tenantID'}, 'tenantID'),
    ('gcp', {k: v for k, v in GCP_PROVIDER_CONFIG.items() if k != 'projectID'}, 'projectID')])
def test_resolve_requires_provider_config_fields(provider, config, missing):
    with pytest.raises(ValueError, match = f'`{missing}` missing'):
        resolve_workload_identity_credentials(provider, Box(make_workload_identity(provider, config)), FakeTokenSource())


# AWS (end-to-end against local fake STS and EC2 endpoints)

class FakeAwsHandler(BaseHTTPRequestHandler):
    requests = []
    expiration = None

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = parse_qs(self.rfile.read(int(self.headers['Content-Length'])).decode())
        action = body['Action'][0]
        FakeAwsHandler.requests.append({'action': action, 'body': body, 'headers': dict(self.headers)})
        if action == 'AssumeRoleWithWebIdentity':
            n = sum(1 for r in FakeAwsHandler.requests if r['action'] == action)
            payload = f'''<AssumeRoleWithWebIdentityResponse xmlns="https://sts.amazonaws.com/doc/2011-06-15/">
  <AssumeRoleWithWebIdentityResult>
    <Credentials>
      <AccessKeyId>ASIAEXCHANGED{n}</AccessKeyId>
      <SecretAccessKey>exchanged-secret-{n}</SecretAccessKey>
      <SessionToken>exchanged-session-token-{n}</SessionToken>
      <Expiration>{FakeAwsHandler.expiration().strftime("%Y-%m-%dT%H:%M:%SZ")}</Expiration>
    </Credentials>
    <AssumedRoleUser><Arn>arn:aws:sts::123456789012:assumed-role/gardener-workload-identity/chaosgarden</Arn><AssumedRoleId>AROA:chaosgarden</AssumedRoleId></AssumedRoleUser>
  </AssumeRoleWithWebIdentityResult>
  <ResponseMetadata><RequestId>1</RequestId></ResponseMetadata>
</AssumeRoleWithWebIdentityResponse>'''
        elif action == 'DescribeVpcs':
            payload = '<DescribeVpcsResponse xmlns="http://ec2.amazonaws.com/doc/2016-11-15/"><requestId>1</requestId><vpcSet/></DescribeVpcsResponse>'
        else:
            self.send_response(400)
            self.end_headers()
            return
        data = payload.encode()
        self.send_response(200)
        self.send_header('Content-Type', 'text/xml')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

@pytest.fixture
def fake_aws(monkeypatch):
    FakeAwsHandler.requests = []
    FakeAwsHandler.expiration = lambda: datetime.now(timezone.utc) + timedelta(hours = 1)
    server = HTTPServer(('127.0.0.1', 0), FakeAwsHandler)
    thread = threading.Thread(target = server.serve_forever, daemon = True)
    thread.start()
    endpoint = f'http://127.0.0.1:{server.server_port}'
    monkeypatch.setenv('AWS_ENDPOINT_URL_STS', endpoint)
    monkeypatch.setenv('AWS_ENDPOINT_URL_EC2', endpoint)
    # make sure nothing from the environment leaks in
    for var in ['AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY', 'AWS_SESSION_TOKEN', 'AWS_PROFILE', 'AWS_WEB_IDENTITY_TOKEN_FILE', 'AWS_ROLE_ARN']:
        monkeypatch.delenv(var, raising = False)
    monkeypatch.setenv('AWS_CONFIG_FILE', '/nonexistent')
    monkeypatch.setenv('AWS_SHARED_CREDENTIALS_FILE', '/nonexistent')
    yield FakeAwsHandler
    server.shutdown()

def test_aws_exchanges_gardener_token_and_signs_ec2_calls_with_exchanged_credentials(fake_aws):
    from chaosgarden.aws import ec2_client

    token_source = FakeTokenSource()
    configuration, secrets = resolve_workload_identity_credentials('aws', Box(make_workload_identity('aws', AWS_PROVIDER_CONFIG)), token_source, region = 'eu-west-1')
    assert configuration == {}
    assert token_source.calls == 0 # credentials are fetched lazily

    client = ec2_client(configuration = {'aws_region': 'eu-west-1'}, secrets = secrets)
    assert client.meta.region_name == 'eu-west-1'
    client.describe_vpcs()

    sts, ec2 = fake_aws.requests
    assert sts['action'] == 'AssumeRoleWithWebIdentity'
    assert sts['body']['WebIdentityToken'] == ['gardener-jwt-1']
    assert sts['body']['RoleArn'] == [AWS_PROVIDER_CONFIG['roleARN']]
    assert sts['body']['RoleSessionName'] == ['chaosgarden']
    assert 'Authorization' not in sts['headers'] # AssumeRoleWithWebIdentity is unsigned
    assert ec2['action'] == 'DescribeVpcs'
    assert 'Credential=ASIAEXCHANGED1/' in ec2['headers']['Authorization']
    assert ec2['headers']['X-Amz-Security-Token'] == 'exchanged-session-token-1'

def test_aws_refreshes_credentials_with_fresh_gardener_token(fake_aws):
    from chaosgarden.aws import ec2_client

    fake_aws.expiration = lambda: datetime.now(timezone.utc) + timedelta(minutes = 5) # within botocore's mandatory refresh window
    token_source = FakeTokenSource()
    _, secrets = resolve_workload_identity_credentials('aws', Box(make_workload_identity('aws', AWS_PROVIDER_CONFIG)), token_source, region = 'eu-west-1')
    client = ec2_client(configuration = {'aws_region': 'eu-west-1'}, secrets = secrets)
    client.describe_vpcs()
    client.describe_vpcs() # same long-lived client, as used throughout a simulation

    sts_requests = [r for r in fake_aws.requests if r['action'] == 'AssumeRoleWithWebIdentity']
    ec2_requests = [r for r in fake_aws.requests if r['action'] == 'DescribeVpcs']
    assert [r['body']['WebIdentityToken'] for r in sts_requests] == [['gardener-jwt-1'], ['gardener-jwt-2']]
    assert 'Credential=ASIAEXCHANGED2/' in ec2_requests[-1]['headers']['Authorization']

def test_aws_session_does_not_fall_back_to_ambient_credentials(fake_aws, monkeypatch):
    from chaosgarden.aws import ec2_client

    monkeypatch.setenv('AWS_ACCESS_KEY_ID', 'AKIAAMBIENT')
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'ambient')
    _, secrets = resolve_workload_identity_credentials('aws', Box(make_workload_identity('aws', AWS_PROVIDER_CONFIG)), FakeTokenSource(), region = 'eu-west-1')
    ec2_client(configuration = {'aws_region': 'eu-west-1'}, secrets = secrets).describe_vpcs()
    ec2 = [r for r in fake_aws.requests if r['action'] == 'DescribeVpcs'][0]
    assert 'AKIAAMBIENT' not in ec2['headers']['Authorization']

def test_aws_ec2_client_without_session_uses_chaosaws(monkeypatch):
    import chaosgarden.aws as aws
    calls = []
    monkeypatch.setattr(aws, 'aws_client', lambda **kwargs: calls.append(kwargs) or 'chaosaws-client')
    secrets = {'aws_access_key_id': 'a', 'aws_secret_access_key': 'b'}
    assert aws.ec2_client(configuration = {'aws_region': 'eu-west-1'}, secrets = secrets) == 'chaosaws-client'
    assert calls == [{'resource_name': 'ec2', 'configuration': {'aws_region': 'eu-west-1'}, 'secrets': secrets}]


def test_aws_ec2_client_with_static_credentials_signs_with_them_via_chaosaws(fake_aws):
    import boto3

    from chaosgarden.aws import ec2_client
    boto3.DEFAULT_SESSION = None # `chaosaws` sets up the default session only once per process
    try:
        client = ec2_client(configuration = {'aws_region': 'eu-west-1'}, secrets = {'aws_access_key_id': 'AKIASTATIC', 'aws_secret_access_key': 'static-secret'})
        client.describe_vpcs()
    finally:
        boto3.DEFAULT_SESSION = None
    ec2 = [r for r in fake_aws.requests if r['action'] == 'DescribeVpcs'][0]
    assert 'Credential=AKIASTATIC/' in ec2['headers']['Authorization']
    assert not [r for r in fake_aws.requests if r['action'] == 'AssumeRoleWithWebIdentity']


# Azure

def test_azure_credential_uses_fresh_gardener_token_as_client_assertion():
    from azure.core.credentials import AccessTokenInfo

    token_source = FakeTokenSource()
    configuration, secrets = resolve_workload_identity_credentials('azure', Box(make_workload_identity('azure', AZURE_PROVIDER_CONFIG)), token_source, azure_cloud = 'AZURE_PUBLIC_CLOUD')
    assert configuration == {'azure_subscription_id': AZURE_PROVIDER_CONFIG['subscriptionID']}
    assert secrets['azure_cloud'] == 'AZURE_PUBLIC_CLOUD'
    assert 'client_secret' not in secrets

    credential = secrets['credential']
    aad = credential._client
    assert aad._tenant_id == AZURE_PROVIDER_CONFIG['tenantID']
    assert aad._client_id == AZURE_PROVIDER_CONFIG['clientID']
    assert aad._authority == 'https://login.microsoftonline.com'

    assertions = []
    def obtain_token_by_jwt_assertion(scopes, assertion, **kwargs):
        assertions.append(assertion)
        return AccessTokenInfo(f'azure-access-token-{len(assertions)}', int(datetime.now().timestamp()) + 30) # short-lived -> no cache hit
    aad.obtain_token_by_jwt_assertion = obtain_token_by_jwt_assertion
    aad.get_cached_access_token = lambda scopes, **kwargs: None

    assert credential.get_token('https://management.azure.com/.default').token == 'azure-access-token-1'
    assert credential.get_token('https://management.azure.com/.default').token == 'azure-access-token-2'
    assert assertions == ['gardener-jwt-1', 'gardener-jwt-2']

def test_azure_credential_uses_authority_of_sovereign_cloud():
    _, secrets = resolve_workload_identity_credentials('azure', Box(make_workload_identity('azure', AZURE_PROVIDER_CONFIG)), FakeTokenSource(), azure_cloud = 'AZURE_CHINA_CLOUD')
    assert secrets['credential']._client._authority == 'https://login.chinacloudapi.cn'

def test_azure_client_builds_management_clients_from_credential():
    from chaosgarden.azure import AzureClient

    _, secrets = resolve_workload_identity_credentials('azure', Box(make_workload_identity('azure', AZURE_PROVIDER_CONFIG)), FakeTokenSource())
    client = AzureClient({'azure_subscription_id': AZURE_PROVIDER_CONFIG['subscriptionID']}, secrets)
    for sdk_client in [client.resourcegraph, client.compute, client.network]:
        policy = sdk_client._client._pipeline._impl_policies
        credential_policies = [p for p in policy if hasattr(p, '_credential')]
        assert credential_policies and credential_policies[0]._credential is secrets['credential']
    assert client.compute._config.subscription_id == AZURE_PROVIDER_CONFIG['subscriptionID']
    assert client.network._config.subscription_id == AZURE_PROVIDER_CONFIG['subscriptionID']


class FakeAzureTransport():
    """Minimal `azure.core` HTTP transport answering ARM network requests from canned responses."""

    def __init__(self, responses):
        self.responses = responses # list of (method, path suffix, status, json body)
        self.requests = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def open(self):
        pass

    def close(self):
        pass

    def send(self, request, **kwargs):
        import requests
        from azure.core.pipeline.transport import RequestsTransportResponse
        from requests.structures import CaseInsensitiveDict

        body = request.body if request.body is None or isinstance(request.body, (str, bytes)) else request.data
        self.requests.append({'method': request.method, 'url': request.url, 'body': json.loads(body) if body else None, 'headers': dict(request.headers)})
        path = urlparse(request.url).path
        for method, suffix, status, payload in self.responses:
            if request.method == method and path.endswith(suffix):
                break
        else:
            raise AssertionError(f'Unexpected request {request.method} {request.url}')
        response = requests.Response()
        response.status_code = status
        response.reason = 'OK'
        response.url = request.url
        response.headers = CaseInsensitiveDict({'Content-Type': 'application/json'})
        import io
        response._content = json.dumps(payload).encode() if payload is not None else b''
        response.raw = io.BytesIO(response._content) # read/closed by the azure-core response wrappers
        from azure.core.rest import HttpRequest as RestHttpRequest
        if isinstance(request, RestHttpRequest):
            from azure.core.rest._requests_basic import RestRequestsTransportResponse
            return RestRequestsTransportResponse(request = request, internal_response = response)
        return RequestsTransportResponse(request, response)

def test_azure_network_operations_used_by_simulation_against_fake_arm():
    # exercises the azure-mgmt-network surface used by `chaosgarden.azure` (operations, models, serialization), as
    # `azure-mgmt-network` is not capped to a major version
    from azure.core.credentials import AccessToken
    from azure.mgmt.network import NetworkManagementClient
    from azure.mgmt.network.models import NetworkSecurityGroup, SecurityRule

    from chaosgarden.azure import (create_nsg, delete_nsg, list_nics, list_nsgs,
                                   update_nic, wait_on_operation)

    rg, sub = 'shoot--myproj--myshoot', AZURE_PROVIDER_CONFIG['subscriptionID']
    vm_id = f'/subscriptions/{sub}/resourceGroups/{rg}/providers/Microsoft.Compute/virtualMachines/vm-1'
    orig_nsg_id = f'/subscriptions/{sub}/resourceGroups/{rg}/providers/Microsoft.Network/networkSecurityGroups/orig'
    nic = {'name': 'nic-1', 'id': f'/subscriptions/{sub}/resourceGroups/{rg}/providers/Microsoft.Network/networkInterfaces/nic-1', 'location': 'westeurope', 'tags': {},
           'properties': {'virtualMachine': {'id': vm_id}, 'networkSecurityGroup': {'id': orig_nsg_id}, 'provisioningState': 'Succeeded'}}
    blocking = {'name': 'blocking', 'id': f'/subscriptions/{sub}/resourceGroups/{rg}/providers/Microsoft.Network/networkSecurityGroups/blocking', 'location': 'westeurope',
                'properties': {'provisioningState': 'Succeeded', 'securityRules': []}}
    transport = FakeAzureTransport([
        ('GET', '/networkInterfaces', 200, {'value': [nic]}),
        ('GET', '/networkSecurityGroups', 200, {'value': [{'name': 'orig', 'id': orig_nsg_id, 'location': 'westeurope', 'properties': {}}]}),
        ('PUT', '/networkSecurityGroups/blocking', 200, blocking),
        ('PUT', '/networkInterfaces/nic-1', 200, nic),
        ('DELETE', '/networkSecurityGroups/blocking', 200, None)])
    credential = SimpleNamespace(get_token = lambda *scopes, **kwargs: AccessToken('azure-access-token', int(datetime.now().timestamp()) + 3600))
    client = SimpleNamespace(network = NetworkManagementClient(credential = credential, subscription_id = sub, transport = transport, polling_interval = 0))

    nics = list_nics(client, rg)
    assert [(n.name, n.virtual_machine.id, n.network_security_group.id, n.tags) for n in nics] == [('nic-1', vm_id, orig_nsg_id, {})]
    assert [n.id for n in list_nsgs(client, rg)] == [orig_nsg_id]

    nsg = NetworkSecurityGroup()
    nsg.name, nsg.location, nsg.security_rules = 'blocking', 'westeurope', [SecurityRule(
        name = 'DenyAllIngress', description = 'Deny', priority = 100, access = 'Deny', direction = 'Inbound', protocol = '*',
        source_address_prefix = '*', source_port_range = '*', destination_address_prefix = '*', destination_port_range = '*')]
    created = wait_on_operation(create_nsg(client, rg, nsg))
    assert created.id == blocking['id']

    nics[0].tags['orig'] = nics[0].network_security_group.id
    nics[0].network_security_group = created
    wait_on_operation(update_nic(client, rg, nics[0]))
    wait_on_operation(delete_nsg(client, rg, 'blocking'))

    puts = [r for r in transport.requests if r['method'] == 'PUT']
    rule = puts[0]['body']['properties']['securityRules'][0]
    assert rule['name'] == 'DenyAllIngress'
    assert {k: rule['properties'][k] for k in ['access', 'direction', 'priority', 'protocol']} == {'access': 'Deny', 'direction': 'Inbound', 'priority': 100, 'protocol': '*'}
    assert puts[1]['body']['properties']['networkSecurityGroup']['id'] == blocking['id']
    assert puts[1]['body']['tags'] == {'orig': orig_nsg_id}
    assert [r['method'] for r in transport.requests][-1] == 'DELETE'
    assert all(r['headers']['Authorization'] == 'Bearer azure-access-token' for r in transport.requests)


# GCP

class FakeGoogleTransport():
    def __init__(self):
        self.requests = []

    def __call__(self, url, method = 'GET', body = None, headers = None, **kwargs):
        self.requests.append({'url': url, 'method': method, 'body': body, 'headers': headers})
        n = len(self.requests)
        if url.startswith('https://sts.googleapis.com/'):
            data = {'access_token': f'federated-{n}', 'issued_token_type': 'urn:ietf:params:oauth:token-type:access_token', 'token_type': 'Bearer', 'expires_in': 3600}
        elif url.startswith('https://iamcredentials.googleapis.com/'):
            data = {'accessToken': f'impersonated-{n}', 'expireTime': (datetime.now(timezone.utc) + timedelta(hours = 1)).strftime('%Y-%m-%dT%H:%M:%SZ')}
        else:
            raise AssertionError(f'Unexpected request to {url}')
        return SimpleNamespace(status = 200, headers = {}, data = json.dumps(data).encode())

def test_gcp_exchanges_fresh_gardener_token_on_every_refresh():
    token_source = FakeTokenSource()
    configuration, secrets = resolve_workload_identity_credentials('gcp', Box(make_workload_identity('gcp', GCP_PROVIDER_CONFIG)), token_source)
    assert configuration == {}
    assert secrets['project_id'] == GCP_PROVIDER_CONFIG['projectID']
    assert 'service_account_info' not in secrets

    credentials = secrets['credentials']
    transport = FakeGoogleTransport()
    credentials.refresh(transport)
    assert credentials.token == 'impersonated-2'
    # google-auth reuses the federated token while valid, so expire it to simulate a long-running simulation
    credentials._impersonated_credentials._source_credentials.expiry = datetime.now(timezone.utc).replace(tzinfo = None) - timedelta(minutes = 1)
    credentials.refresh(transport)
    assert credentials.token == 'impersonated-4'

    sts_requests = [r for r in transport.requests if urlparse(r['url']).hostname == 'sts.googleapis.com']
    assert len(sts_requests) == 2
    sts_bodies = [parse_qs(r['body'].decode() if isinstance(r['body'], bytes) else r['body']) for r in sts_requests]
    assert [b['subject_token'] for b in sts_bodies] == [['gardener-jwt-1'], ['gardener-jwt-2']]
    assert sts_bodies[0]['audience'] == [GCP_PROVIDER_CONFIG['credentialsConfig']['audience']]
    impersonation = [r for r in transport.requests if urlparse(r['url']).hostname == 'iamcredentials.googleapis.com']
    assert impersonation[0]['url'] == GCP_PROVIDER_CONFIG['credentialsConfig']['service_account_impersonation_url']

@pytest.mark.parametrize('field, url', [
    ('token_url', 'https://attacker.example.com/v1/token'),
    ('token_url', 'http://sts.googleapis.com/v1/token'),
    ('service_account_impersonation_url', 'https://attacker.example.com/v1/projects/-/serviceAccounts/x:generateAccessToken'),
    ('token_info_url', 'https://attacker.example.com/v1/introspect'),
    ('token_url', 'https://sts.googleapis.com:8443/v1/token'),
    ('token_url', 'https://sts.googleapis.com:notaport/v1/token'),
    ('token_url', 'https://user:pass@sts.googleapis.com/v1/token'),
    ('service_account_impersonation_url', 'https://iamcredentials.googleapis.com:80/v1/projects/-/serviceAccounts/x:generateAccessToken')])
def test_gcp_rejects_credentials_config_pointing_to_foreign_endpoints(field, url):
    config = json.loads(json.dumps(GCP_PROVIDER_CONFIG))
    config['credentialsConfig'][field] = url
    token_source = FakeTokenSource()
    with pytest.raises(ValueError, match = f'credentialsConfig.{field}'):
        resolve_workload_identity_credentials('gcp', Box(make_workload_identity('gcp', config)), token_source)
    assert token_source.calls == 0

@pytest.mark.parametrize('overrides', [
    # endpoints consistent with a foreign universe domain must not pass the endpoint validation
    {'universe_domain': 'evil.example', 'token_url': 'https://sts.evil.example/v1/token', 'service_account_impersonation_url': 'https://iamcredentials.evil.example/v1/projects/-/serviceAccounts/x:generateAccessToken'},
    {'universe_domain': 'evil.example', 'token_url': 'https://sts.evil.example/v1/token'},
    {'universe_domain': 'evil.example'}])
def test_gcp_rejects_foreign_universe_domain(overrides):
    config = json.loads(json.dumps(GCP_PROVIDER_CONFIG))
    config['credentialsConfig'].update(overrides)
    token_source = FakeTokenSource()
    with pytest.raises(ValueError, match = 'credentialsConfig.universe_domain'):
        resolve_workload_identity_credentials('gcp', Box(make_workload_identity('gcp', config)), token_source)
    assert token_source.calls == 0

def test_gcp_accepts_missing_universe_domain_as_default():
    config = json.loads(json.dumps(GCP_PROVIDER_CONFIG))
    del config['credentialsConfig']['universe_domain']
    _, secrets = resolve_workload_identity_credentials('gcp', Box(make_workload_identity('gcp', config)), FakeTokenSource())
    assert secrets['credentials'] is not None

def test_gcp_accepts_explicit_default_port():
    config = json.loads(json.dumps(GCP_PROVIDER_CONFIG))
    config['credentialsConfig']['token_url'] = 'https://sts.googleapis.com:443/v1/token'
    _, secrets = resolve_workload_identity_credentials('gcp', Box(make_workload_identity('gcp', config)), FakeTokenSource())
    assert secrets['credentials'] is not None

def test_gcp_rejects_non_external_account_credentials_config():
    config = json.loads(json.dumps(GCP_PROVIDER_CONFIG))
    config['credentialsConfig']['type'] = 'service_account'
    with pytest.raises(ValueError, match = 'external_account'):
        resolve_workload_identity_credentials('gcp', Box(make_workload_identity('gcp', config)), FakeTokenSource())

def test_gcp_ignores_credential_source_from_config():
    config = json.loads(json.dumps(GCP_PROVIDER_CONFIG))
    config['credentialsConfig']['credential_source'] = {'file': '/etc/passwd'}
    token_source = FakeTokenSource()
    _, secrets = resolve_workload_identity_credentials('gcp', Box(make_workload_identity('gcp', config)), token_source)
    secrets['credentials'].refresh(FakeGoogleTransport())
    assert token_source.calls == 1

def test_gcp_compute_client_and_project_id_from_workload_identity_secrets():
    from chaosgarden.gcp import compute_client, project_id_from_secrets

    _, secrets = resolve_workload_identity_credentials('gcp', Box(make_workload_identity('gcp', GCP_PROVIDER_CONFIG)), FakeTokenSource())
    client = compute_client(secrets)
    assert client._http.credentials is secrets['credentials']
    assert project_id_from_secrets(secrets) == GCP_PROVIDER_CONFIG['projectID']

def test_gcp_project_id_from_service_account_info_still_works():
    from chaosgarden.gcp import project_id_from_secrets
    assert project_id_from_secrets({'service_account_info': {'project_id': 'static-project'}}) == 'static-project'


#############################################################
# End-to-end tests of `resolve_cloud_provider_simulation`  #
#############################################################

def test_simulation_resolves_aws_workload_identity(patch_garden, fake_aws):
    import chaosgarden.aws.actions as aws_actions
    garden = patch_garden(make_garden('aws', provider_config = AWS_PROVIDER_CONFIG))

    simulation, zone, filters, configuration, secrets = resolve('run_cloud_provider_network_failure_simulation', zone = 1)

    assert simulation is aws_actions.run_network_failure_simulation
    assert zone == 'zone-b'
    assert configuration == {'aws_region': 'eu-west-1'}
    assert set(secrets) == {'aws_session'}
    assert filters['instances'] == [{'Name': 'tag-key', 'Values': [f'kubernetes.io/cluster/{TECHNICAL_ID}']}]
    assert not [r for r in garden.reads if r[0] == 'secrets'] # no secret read for Workload Identity
    assert ('workloadidentities', PROJECT_NAMESPACE, 'infra') in garden.reads
    assert len(garden.posts) == 1 # one eager token request to fail fast

def test_simulation_fails_fast_without_token_permission(patch_garden):
    patch_garden(make_garden('aws', provider_config = AWS_PROVIDER_CONFIG, token_error = ApiException(status = 403, reason = 'Forbidden')))
    with pytest.raises(PermissionError, match = 'workloadidentities/token'):
        resolve('run_cloud_provider_compute_failure_simulation')

def test_simulation_resolves_azure_workload_identity(patch_garden):
    import chaosgarden.azure.actions as azure_actions
    patch_garden(make_garden('azure', provider_config = AZURE_PROVIDER_CONFIG))

    simulation, zone, filters, configuration, secrets = resolve('run_cloud_provider_compute_failure_simulation')

    assert simulation is azure_actions.run_compute_failure_simulation
    assert configuration == {
        'azure_region': 'westeurope',
        'azure_resource_group': TECHNICAL_ID,
        'azure_subscription_id': AZURE_PROVIDER_CONFIG['subscriptionID']}
    assert set(secrets) == {'azure_cloud', 'credential'}

def test_simulation_resolves_gcp_workload_identity(patch_garden):
    import chaosgarden.gcp.actions as gcp_actions
    patch_garden(make_garden('gcp', provider_config = GCP_PROVIDER_CONFIG))

    simulation, zone, filters, configuration, secrets = resolve('rollback_cloud_provider_network_failure_simulation')

    assert simulation is gcp_actions.rollback_network_failure_simulation
    assert configuration is None
    assert set(secrets) == {'credentials', 'project_id'}
    assert filters == {'instances': f'labels.k8s-cluster-name={TECHNICAL_ID}', 'networks': f'name={TECHNICAL_ID}'}

def test_simulation_rejects_workload_identity_for_unsupported_provider(patch_garden):
    garden = patch_garden(make_garden('openstack', provider_config = {}))
    with pytest.raises(ValueError, match = 'not supported for cloud provider openstack'):
        resolve('run_cloud_provider_compute_failure_simulation')
    assert garden.posts == [] # no token requested

@pytest.mark.parametrize('use_secret_binding', [True, False])
def test_simulation_with_static_credentials_is_unchanged(patch_garden, use_secret_binding):
    garden = patch_garden(make_garden('aws', credentials_ref_kind = 'Secret', use_secret_binding = use_secret_binding))

    _, _, _, configuration, secrets = resolve('run_cloud_provider_compute_failure_simulation')

    assert configuration == {'aws_region': 'eu-west-1'}
    assert secrets == {'aws_access_key_id': 'AKIASTATIC', 'aws_secret_access_key': 'static-secret'}
    assert garden.posts == []
