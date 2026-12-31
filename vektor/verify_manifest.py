"""Verify frozen original files. Platform-independent Windows manifest paths."""
import hashlib
import json
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]

def main():
    rows=json.loads((ROOT/'docs/mvp/checkpoint_manifest.json').read_text(encoding='utf-8-sig'))
    mismatch=[]
    for row in rows:
        f=ROOT.joinpath(*row['path'].replace('\\','/').split('/'))
        if not f.is_file() or hashlib.sha256(f.read_bytes()).hexdigest()!=row['sha256']:
            mismatch.append(row['path'])
    print(f'Frozen checkpoint files: {len(rows)-len(mismatch)}/{len(rows)} unchanged.')
    if mismatch: raise SystemExit('Mismatch: '+', '.join(mismatch))

if __name__=='__main__':main()
