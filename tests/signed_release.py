"""Offline release trust and content tests. No device files are changed."""
from io import BytesIO
from pathlib import Path
import json
import runpy
import subprocess
import sys
import tempfile
from zipfile import ZIP_DEFLATED, ZipFile

base=Path(__file__).resolve().parents[1]
release=runpy.run_path(str(base/'py_modules/powercell_release.py'))
bundle=Path(sys.argv[1]).read_bytes()
sig=Path(sys.argv[2]).read_bytes()
release['verify_bytes'](bundle,sig)
data=release['read_bundle'](bundle,'v1.0.3')
assert set(data)==release['UPDATE_FILES']
for blob,sign in ((bundle[:-1]+bytes([bundle[-1]^1]),sig),(bundle,bytes([sig[0]^1])+sig[1:])):
    try:release['verify_bytes'](blob,sign)
    except release['UpdateError']:pass
    else:raise AssertionError('accepted corrupted signature or data')
bad=BytesIO()
with ZipFile(bad,'w',compression=ZIP_DEFLATED) as z:
    for n,d in data.items():z.writestr(n,d)
    z.writestr('unapproved-extra.txt','invalid additional content')
for candidate,tag in ((bad.getvalue(),'v1.0.3'),(bundle,'v1.0.4'),(b'invalid zip','v1.0.3')):
    try:release['read_bundle'](candidate,tag)
    except release['UpdateError']:pass
    else:raise AssertionError('accepted invalid release contents')
assert release['version']('v1.0.3')>release['version']('1.0.2')
print('Valid signature accepted; corrupted, unexpected, and version-mismatched artifacts rejected.')
