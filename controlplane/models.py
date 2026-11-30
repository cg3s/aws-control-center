from ipaddress import IPv4Address, ip_network, summarize_address_range
from typing import Literal, Annotated
from pydantic import BaseModel, Field, ConfigDict, field_validator, model_validator


class Strict(BaseModel):
    model_config = ConfigDict(extra='forbid')


class Target(Strict):
    profile: str = Field(min_length=1, max_length=80)
    region: str
    service: Literal['ec2', 'lightsail']
    instance: str = Field(min_length=1, max_length=200)
    # Filled by the server at submission, never inferred from an active UI account.
    account_id: str = ''
    partition: str = ''
    generation: str = ''
    period: Literal[60, 300] = 300
    created_at: str = ''


class FirewallRule(Strict):
    protocol: Literal['tcp', 'udp']
    from_port: int = Field(ge=1, le=65535)
    to_port: int = Field(ge=1, le=65535)
    cidr: str = Field(min_length=1, max_length=64)

    @field_validator('cidr')
    @classmethod
    def normalize_cidr(cls, value):
        return str(ip_network(value.strip(), strict=False))

    @model_validator(mode='after')
    def validate_port_range(self):
        if self.from_port > self.to_port:
            raise ValueError('End port must be at least the start port')
        return self


class LightsailRule(Strict):
    protocol: Literal['tcp', 'udp', 'all', 'icmp', 'icmpv6']
    from_port: int = Field(ge=-1, le=65535)
    to_port: int = Field(ge=-1, le=65535)
    sources: list[Annotated[str, Field(max_length=100)]] = Field(default_factory=list, max_length=60)
    browser_access: bool = False

    @model_validator(mode='after')
    def validate_ports(self):
        start, end = self.from_port, self.to_port
        if self.protocol in ('icmp', 'icmpv6'):
            if max(start, end) > 255 or (start == -1 and end != -1):
                raise ValueError('ICMP type and code must be -1 or 0–255')
        elif self.protocol == 'all' and (start, end) != (0,65535):
            raise ValueError('Lightsail all-protocol rules require ports 0–65535')
        elif start < 0 or end < start:
            raise ValueError('Invalid Lightsail port range')
        if self.browser_access and (self.protocol, start, end) not in (('tcp',22,22), ('tcp',3389,3389)):
            raise ValueError('Lightsail browser access requires SSH or RDP')
        return self


class LightsailFirewall(Strict):
    ipv4: list[LightsailRule] | None = Field(default=None, max_length=60)
    ipv6: list[LightsailRule] | None = Field(default=None, max_length=60)

    @model_validator(mode='after')
    def normalize_sources(self):
        for version, rules in ((4,self.ipv4), (6,self.ipv6)):
            if rules is None:
                continue
            count = 0
            for rule in rules:
                if (rule.protocol == 'icmp' and version != 4) or (rule.protocol == 'icmpv6' and version != 6):
                    raise ValueError('ICMP protocol does not match the address family')
                if rule.browser_access and version != 4:
                    raise ValueError('Configure the Lightsail browser access source under IPv4')
                networks = set()
                for source in rule.sources:
                    if '-' in source and version == 4:
                        first, last = (IPv4Address(part.strip()) for part in source.split('-', 1))
                        networks.update(summarize_address_range(first, last))
                    else:
                        networks.add(ip_network(source.strip(), strict=False))
                if any(net.version != version for net in networks):
                    raise ValueError('Source address does not match the firewall IP family')
                rule.sources = sorted(str(net) for net in networks)
                count += max(1,len(rule.sources) + int(rule.browser_access))
            if count > 60:
                raise ValueError('Lightsail allows up to 60 sources per IP family')
        return self


class Launch(Strict):
    every_boot: str = Field(default='', max_length=40000)
    user_data: str = Field(default='', max_length=40000)
    ssh_public_key: str = Field(default='', max_length=12000)
    root_password: str = Field(default='', max_length=256, repr=False)
    root_login: Literal['disabled', 'key', 'password'] = 'disabled'
    password_auth: bool = False
    username: str = Field(default='', pattern=r'^[a-z_][a-z0-9_-]{0,31}$|^$')
    firewall_rules: list[FirewallRule] = Field(default_factory=list, max_length=50)


class CreateOptions(Strict):
    open_firewall: bool = False
    lightsail_firewall: LightsailFirewall | None = None
    inherit_user_data: bool = False
    blueprint_id: str = ''
    bundle_id: str = ''
    availability_zone: str = ''
    image_id: str = ''
    instance_type: str = ''
    subnet_id: str = ''
    security_group_ids: list[str] = Field(default_factory=list, max_length=20)
    disk_gib: int = Field(default=20, ge=8, le=16384)
    public_ip: bool = False
    key_pair_name: str = ''
    instance_profile_arn: str = ''
    launch_template_id: str = ''
    launch_template_version: str = ''
    tags: dict[str, str] = Field(default_factory=dict, max_length=40)
    bootstrap_id: str = ''
    launch: Launch = Field(default_factory=Launch)


class JobItem(Strict):
    kind: Literal['create', 'delete', 'start', 'stop', 'reboot', 'rotate_ip', 'script', 'bootstrap_verify',
                  'firewall', 'bind_key', 'boot_retry', 'guest_firewall']
    public_key: str = Field(default='',max_length=15000)
    remove_key: bool = False
    key_username: str = Field(default='',pattern=r'^[a-z_][a-z0-9_-]{0,31}$|^$')
    interface_id: str = Field(default='',max_length=64)
    target: Target
    options: CreateOptions = Field(default_factory=CreateOptions)
    script_id: str = ''
    connection_id: str = ''
    parameters: dict[Annotated[str, Field(pattern=r'^[A-Za-z_][A-Za-z0-9_]{0,63}$')], str] = Field(default_factory=dict, max_length=40)


class JobRequest(Strict):
    request_key: str = Field(min_length=8, max_length=100)
    items: list[JobItem] = Field(min_length=1, max_length=100)
    confirm: str = ''
    preview_id: str = ''


class ConfigDocument(Strict):
    kind: Literal['bootstrap', 'script', 'connection', 'rule']
    name: str = Field(min_length=1, max_length=100)
    payload: dict


class BootstrapUpdate(Strict):
    name: str = Field(min_length=1, max_length=100)
    version: int = Field(ge=1)
    payload: dict


class Connection(Strict):
    resource_key: str = Field(default='', max_length=500)
    username: str = Field(pattern=r'^[a-z_][a-z0-9_-]{0,31}$')
    port: int = Field(default=22, ge=1, le=65535)
    private_key: str = Field(default='', max_length=20000, repr=False)
    password: str = Field(default='', max_length=512, repr=False)
    fingerprint: str = Field(pattern=r'^SHA256:[A-Za-z0-9+/]{43}$')
    address: Literal['public', 'private'] = 'public'
    sudo: bool = False


class Script(Strict):
    body: str = Field(min_length=1, max_length=40000)
    timeout: int = Field(default=120, ge=1, le=1800)
    idempotent: bool = False
    parameters: dict[Annotated[str, Field(pattern=r'^[A-Za-z_][A-Za-z0-9_]{0,63}$')], str] = Field(default_factory=dict, max_length=40)


class Selector(Strict):
    profiles: list[str] = Field(default_factory=list, max_length=20)
    region: str = 'all'
    service: Literal['all', 'ec2', 'lightsail'] = 'all'
    tags: dict[str, str] = Field(default_factory=dict, min_length=1, max_length=10)


class Rule(Strict):
    targets: list[Target] = Field(default_factory=list, max_length=100)
    selector: Selector | None = None
    aggregation: Literal['instance', 'group'] = 'instance'
    metric: Literal['inbound', 'outbound', 'total', 'rate_mbps'] = 'total'
    window: Literal['5m', '1h', 'day', 'month'] = '1h'
    threshold: float = Field(gt=0, le=1000000000)
    recovery: float | None = Field(default=None, ge=0)
    consecutive: int = Field(default=2, ge=1, le=100)
    cooldown: int = Field(default=3600, ge=300, le=2592000)
    daily_limit: int = Field(default=3, ge=1, le=100)
    timezone: str = 'UTC'
    period: Literal[60, 300] = 300
    enabled: bool = True
    mode: Literal['notify', 'execute'] = 'notify'
    actions: list[Literal['notify', 'script', 'stop']] = Field(default_factory=lambda: ['notify'], min_length=1, max_length=3)
    script_id: str = ''
    connection_id: str = ''
    script_parameters: dict[Annotated[str, Field(pattern=r'^[A-Za-z_][A-Za-z0-9_]{0,63}$')], str] = Field(default_factory=dict, max_length=40)
    maintenance_until: str = ''
