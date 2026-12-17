"""Smoke-test the IDCheck BVN lookup with the configured key.

This makes one real call and prints the
HTTP status, IDCheck's error code if any, and the *shape* of `data` -- key
names and value types only, never the values -- then runs the same lookup
through identity_helper to show whether the adapter read it.

Run (PowerShell), from payverve-backend, with IDCHECK_API_KEY set in .env:
    $env:ENV='development'; $env:PYTHONPATH='.'
    .\\venv\\Scripts\\python scripts\\idcheck_sandbox_check.py <11-digit test bvn>

With a sandbox key (sk_test_) any 11-digit BVN returns made-up test data;
00000000000 returns verdict MISMATCH (no record). Never pass a customer's BVN.
"""
import sys
import uuid

import requests

import src.resources  # noqa: F401  (import order: resources before middlewares)
import config
from src.middlewares import identity_helper as ih


def shape(value, depth=0):
    if isinstance(value, dict) and depth < 3:
        return {k: shape(v, depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [shape(value[0], depth + 1)] if value else []
    return type(value).__name__


def main():
    if len(sys.argv) != 2 or not sys.argv[1].isdigit() or len(sys.argv[1]) != 11:
        print(__doc__)
        return 2

    bvn = sys.argv[1]
    config.identity_provider = 'idcheck'

    if not ih.is_configured():
        print('IDCHECK_API_KEY is not set; nothing to test.')
        return 2

    base = (config.idcheck_base_url or 'https://api.idcheck.ng').rstrip('/')
    r = requests.post(f'{base}/v1/identity/bvn/advance',
                      json={'bvn': bvn},
                      headers={'Authorization': f'Bearer {config.idcheck_api_key.strip()}',
                               'Idempotency-Key': str(uuid.uuid4()),
                               'accept': 'application/json'},
                      timeout=ih.IDENTITY_TIMEOUT)
    try:
        body = r.json()
    except ValueError:
        body = None

    print(f'HTTP {r.status_code}')
    if isinstance(body, dict):
        print(f"success={body.get('success')!r} message={body.get('message')!r}")
        if body.get('error'):
            err = body['error']
            print(f"error code={err.get('code')!r} name={err.get('name')!r} "
                  f"message={err.get('message')!r}")
        data = body.get('data') if isinstance(body.get('data'), dict) else {}
        print(f"verdict={data.get('verdict')!r} environment={data.get('environment')!r}")
        print('record shape:', shape(data.get('data')))
    else:
        print('non-JSON body:', r.text[:200])

    rec = ih.lookup_bvn(bvn)
    if rec is ih.BVN_NOT_FOUND:
        print('adapter: BVN_NOT_FOUND')
    elif rec is None:
        print('adapter: no usable answer')
    else:
        print('adapter read these fields:',
              sorted(k for k, v in rec.items() if v not in (None, '')))
    return 0


if __name__ == '__main__':
    sys.exit(main())
