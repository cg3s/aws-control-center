import base64
import hashlib
import shlex
from cryptography.hazmat.primitives import serialization
from fastapi import HTTPException
from pydantic import Field
from .models import Strict
from .resources import enabled_profiles


def public_key(value):
    try:
        canonical = serialization.load_ssh_public_key(value.strip().encode()).public_bytes(
            serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode()
    except (ValueError, TypeError):
        raise HTTPException(400,'无效的 SSH 公钥')
    digest = hashlib.sha256(base64.b64decode(canonical.split()[1])).digest()
    return canonical,'SHA256:'+base64.b64encode(digest).decode().rstrip('=')


class KeyImport(Strict):
    name: str = Field(min_length=1,max_length=255)
    public_key: str = Field(min_length=1,max_length=15000)


def register(router,web):
    @router.post('/ec2/key-pairs')
    def import_key(profile: str, region: str, data: KeyImport):
        if profile not in enabled_profiles(web):
            raise HTTPException(400,'请选择启用的账户')
        web.check_region(region, profile)
        key,fingerprint = public_key(data.public_key)
        web.mutation_client(profile,'ec2',region).import_key_pair(KeyName=data.name,PublicKeyMaterial=key.encode())
        web.audit('web','key-pair',profile=profile,region=region,resource=data.name,operation='import',detail=fingerprint)
        return {'name':data.name,'fingerprint':fingerprint}


def bind_script(key,remove=False):
    # Executed as the target user. Preserve existing authorized-key options.
    return {'timeout':60,'body':"""set -eu
umask 077
mkdir -p "$HOME/.ssh"
cd "$HOME/.ssh"
chmod 700 .
exec 9>awscc-keys.lock
flock -x 9
touch authorized_keys
chmod 600 authorized_keys
key="""+shlex.quote(key)+"""
blob=${key#* }
""" + ("""tmp=$(mktemp .authorized_keys.XXXXXXXX)
trap 'rm -f "$tmp"' EXIT
awk -v blob="$blob" '{matchkey=0; for(i=2;i<=NF;i++) if ($i==blob && $(i-1) ~ /^(ssh-|ecdsa-|sk-)/) matchkey=1; if(!matchkey) print}' authorized_keys > "$tmp"
chmod 600 "$tmp"
mv -- "$tmp" authorized_keys
""" if remove else """if ! awk -v blob="$blob" '{for(i=2;i<=NF;i++) if ($i==blob && $(i-1) ~ /^(ssh-|ecdsa-|sk-)/) found=1} END{exit !found}' authorized_keys; then
    printf '\\n%s\\n' "$key" >> authorized_keys
fi
""")}


def ssm_bind_command(username, key):
    # Restrict the file write to the requested Linux user, even though SSM starts as root.
    user = shlex.quote(username)
    body = bind_script(key)['body']
    return f"""set -eu
user={user}
entry=$(getent passwd "$user")
IFS=: read -r login _ _ _ _ home _ <<< "$entry"
[[ "$login" == "$user" && "$home" == /* && "$home" != / && -d "$home" ]]
runuser -u "$user" -- env HOME="$home" /bin/bash -s <<'AWSCC_KEY_BIND'
{body}
AWSCC_KEY_BIND
"""
