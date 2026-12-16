from chaosaws import aws_client
from chaoslib.types import Configuration, Secrets


def ec2_client(configuration: Configuration = None, secrets: Secrets = None):
    # a pre-built `boto3.Session` (e.g. with refreshable Workload Identity credentials, see `chaosgarden.garden`) takes
    # precedence over the static credentials/profiles/roles supported by `chaosaws`
    if secrets and secrets.get('aws_session') is not None:
        return secrets['aws_session'].client('ec2', region_name = (configuration or {}).get('aws_region'))
    return aws_client(resource_name = 'ec2', configuration = configuration, secrets = secrets)
