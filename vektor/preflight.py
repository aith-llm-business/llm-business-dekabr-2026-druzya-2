"""Release configuration validation: no network, no secrets in output.

Run inside the container with the supplied env file. This checks configuration,
not availability of Disputa, CRM, DNS, TLS or the remote account permissions.
"""
from __future__ import annotations
import os
import re
from urllib.parse import urlsplit
from .accounts import NAMES, MANAGER
from .crm import CRM
from .live import BASE_URL, read_limit, DEFAULT_PROCESS_RESERVE, DEFAULT_RUN_RESERVE


def release_errors():
    env = os.environ
    errors = []
    for name, expected in {'MVP_PUBLIC':'1','MVP_AUTH_REQUIRED':'1','MVP_ALLOW_CUSTOM_LIVE':'1',
                           'MVP_OPTIMIZED_PIPELINE':'1','MVP_VERIFICATION_WORKERS':'3'}.items():
        if env.get(name) != expected:
            errors.append(f'{name} must be {expected} for the final release profile')
    if env.get('MVP_FAST_PIPELINE','0') not in ('0','1'):
        errors.append('MVP_FAST_PIPELINE must be 0 or 1')
    domain=env.get('VEKTOR_DOMAIN','')
    if (len(domain)>253 or not re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+',domain)
            or domain.casefold().endswith(('.example.com','.example.org','.example.net','.invalid','.test')) or domain in ('example.com','localhost')):
        errors.append('VEKTOR_DOMAIN must be the real DNS hostname (no URL or port)')
    passwords=[env.get(var,'') for var in (NAMES|MANAGER).values()]
    if any(not 16<=len(p)<=128 for p in passwords) or len(set(passwords))!=len(passwords):
        errors.append('Set distinct 16–128 character passwords for all three accounts')
    key=env.get('OPENAI_API_KEY') or env.get('DISPUTA_API_KEY','')
    if not key.startswith('sk-disputa-') or len(key)<=len('sk-disputa-') or (env.get('OPENAI_BASE_URL') or BASE_URL).rstrip('/')!=BASE_URL:
        errors.append('Configure the course Disputa key and exact gateway URL')
    try:
        per_run=read_limit('MVP_RUN_RESERVE_USD',DEFAULT_RUN_RESERVE)
        per_day=read_limit('MVP_PROCESS_RESERVE_USD',DEFAULT_PROCESS_RESERVE)
        if per_run<0.35 or per_day<per_run:
            errors.append('Set a per-run reserve >= 0.35 and daily reserve >= per-run reserve')
    except (ValueError,TypeError):
        errors.append('Invalid finite API reservation limits')
    cfg={k:v for k,v in env.items() if k.startswith('MVP_CRM_')}
    crm=CRM(None,public=True,auth_required=True,config=cfg)
    if crm.mode!='espo' or not crm.provider or urlsplit(crm.provider.base).scheme!='https':
        errors.append('Configure HTTPS EspoCRM, a dedicated API key and allowed synthetic deal IDs')
    if crm.task_config_error or not crm.owner_map.get('vektor-manager'):
        errors.append('Configure MVP_CRM_TASK_OWNER_MAP with vektor-manager and valid IDs')
    return errors


def main():
    errors=release_errors()
    if errors:
        print('RELEASE PREFLIGHT FAILED:')
        for error in errors: print('- '+error)
        return 1
    print('RELEASE PREFLIGHT OK: configuration only; network/TLS/CRM permissions still require smoke tests.')
    return 0


if __name__=='__main__':
    raise SystemExit(main())
