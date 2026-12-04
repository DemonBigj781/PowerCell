"""Manual, signed updates for Jack's private PowerCell releases."""
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import stat
import subprocess
import tempfile
import threading
from zipfile import BadZipFile, ZipFile

REPO = "DemonBigj781/PowerCell"
PUBLIC_KEY = """-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEAYK4q1W3Fb4tKPs3RYHbDYdvJ2axOI60kZm3PTs9WfmU=
-----END PUBLIC KEY-----"""
ZIP_NAME = "PowerCell-update.zip"
SIG_NAME = "PowerCell-update.sig"
ZIP_LIMIT = 2 * 1024 * 1024
FILE_LIMIT = 1024 * 1024
UPDATE_FILES = frozenset(("main.py", "package.json", "dist/index.js",
                         "py_modules/hardware_locks.py", "py_modules/fan_calibration.py",
                         "py_modules/telemetry.py", "py_modules/powercell_release.py"))
LOCK = threading.Lock()

class UpdateError(Exception):
    pass

def version(tag):
    match = re.fullmatch(r"v?(\d{1,5})\.(\d{1,5})\.(\d{1,5})", tag or "")
    if not match:
        raise UpdateError("Release version is not a supported stable version.")
    return tuple(int(x) for x in match.groups())

def gh_bytes(args, limit):
    # Existing CLI credentials stay with the logged-in Deck user. Its output
    # is never trusted to authorize a root installation: the signature is.
    try:
        account = pwd.getpwnam(os.environ["DECKY_USER"])
    except (KeyError, TypeError) as e:
        raise UpdateError("Decky could not identify the current Deck user.") from e
    if account.pw_uid == 0:
        raise UpdateError("GitHub CLI authentication must belong to the Deck user, not root.")
    gh = next((p for p in ("/usr/bin/gh", "/home/linuxbrew/.linuxbrew/bin/gh") if os.path.isfile(p)), None)
    if not gh:
        raise UpdateError("GitHub CLI is needed to read this private release.")
    with tempfile.TemporaryFile() as output:
        try:
            subprocess.run(["/usr/bin/prlimit", f"--fsize={limit}:{limit}", "--",
                            "/usr/bin/runuser", "-u", account.pw_name, "--", "/usr/bin/env", "-i",
                            f"HOME={account.pw_dir}", f"USER={account.pw_name}", "PATH=/usr/bin:/bin",
                            "GH_PROMPT_DISABLED=1", "GH_NO_UPDATE_NOTIFIER=1", gh, *args],
                           check=True,timeout=25,stdout=output,stderr=subprocess.DEVNULL,
                           env={"PATH":"/usr/bin:/bin","LC_ALL":"C"})
        except (OSError,subprocess.SubprocessError) as e:
            raise UpdateError("GitHub download failed. Check the Deck user's GitHub CLI login.") from e
        output.seek(0)
        return output.read(limit+1)

def verify_bytes(bundle, signature, pubkey=PUBLIC_KEY):
    if not bundle or len(bundle)>ZIP_LIMIT or len(signature)!=64:
        raise UpdateError("Release archive or signature size is invalid.")
    with tempfile.TemporaryDirectory(prefix="powercell-signature-") as temp:
        d=Path(temp)
        (d/"key").write_text(pubkey)
        (d/"bundle").write_bytes(bundle)
        (d/"sig").write_bytes(signature)
        try:
            subprocess.run(["/usr/bin/openssl","pkeyutl","-verify","-pubin","-inkey",str(d/"key"),
                            "-rawin","-in",str(d/"bundle"),"-sigfile",str(d/"sig")],
                           check=True,timeout=5,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                           env={"PATH":"/usr/bin:/bin","LC_ALL":"C"})
        except (OSError,subprocess.SubprocessError) as e:
            raise UpdateError("Release signature did not verify. Nothing installed.") from e

def read_bundle(bundle, tag):
    try:
        with ZipFile(BytesIO(bundle)) as z:
            files=z.infolist()
            if len(files)!=len(UPDATE_FILES) or {x.filename for x in files}!=UPDATE_FILES:
                raise UpdateError("Release contains unexpected or missing files.")
            if any(x.is_dir() or stat.S_ISLNK(x.external_attr>>16) or not 0<x.file_size<=FILE_LIMIT for x in files):
                raise UpdateError("Release contains an invalid entry.")
            data={x.filename:z.read(x) for x in files}
        pkg=json.loads(data["package.json"])
        if pkg.get("name")!="powercell" or version(pkg.get("version"))!=version(tag):
            raise UpdateError("Release and bundle versions do not match.")
        for name,content in data.items():
            if name.endswith(".py"):
                compile(content,name,"exec")
        return data
    except UpdateError:
        raise
    except (BadZipFile,SyntaxError,ValueError,TypeError,KeyError,OSError,RuntimeError) as e:
        raise UpdateError("Release contents could not be validated.") from e

def root_owned_dir(path):
    st=path.lstat()
    return stat.S_ISDIR(st.st_mode) and st.st_uid==0 and not (st.st_mode & 0o022)

def install(root,data):
    if root.name!="PowerCell" or not root_owned_dir(root):
        raise UpdateError("PowerCell installation directory ownership is unexpected.")
    if not all(root_owned_dir(root/d) for d in ("dist","py_modules")):
        raise UpdateError("PowerCell subdirectories must be administrator-owned.")
    order=sorted(data,key=lambda n:(n in {"main.py","package.json"},n=="package.json",n))
    for name in order:
        st=(root/name).lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_uid!=0 or st.st_mode & 0o022:
            raise UpdateError("Unexpected installed file permissions. Nothing changed.")
    with tempfile.TemporaryDirectory(prefix=".powercell-update-",dir=root) as tmp:
        stage=Path(tmp)
        for i,n in enumerate(order):
            old=root/n
            shutil.copy2(old,stage/f"old{i}")
            new=stage/f"new{i}"
            new.write_bytes(data[n])
            new.chmod(stat.S_IMODE(old.stat().st_mode))
        backup=Path(tempfile.mkdtemp(prefix=".powercell-rollback-",dir=root))
        for i,n in enumerate(order):
            copy=backup/n
            copy.parent.mkdir(parents=True,exist_ok=True)
            shutil.copy2(stage/f"old{i}",copy)
        changed=[]
        try:
            for i,n in enumerate(order):
                (stage/f"new{i}").replace(root/n)
                changed.append((i,n))
        except OSError as e:
            for i,n in reversed(changed):
                (stage/f"old{i}").replace(root/n)
            raise UpdateError("Installation failed; previous files restored.") from e

def update_now():
    if not LOCK.acquire(blocking=False):
        return {"status":"error","message":"A PowerCell update is already running."}
    try:
        from fan_calibration import active, UNIT
        if active(UNIT):
            raise UpdateError("Wait for fan calibration to finish before updating.")
        root=Path(os.environ["DECKY_PLUGIN_DIR"])
        installed=json.loads((root/"package.json").read_text())["version"]
        meta=json.loads(gh_bytes(["api",f"repos/{REPO}/releases/latest"],131072))
        tag=meta.get("tag_name")
        if meta.get("draft") or meta.get("prerelease"):
            raise UpdateError("Latest release is not a stable PowerCell update.")
        if version(tag)<=version(installed):
            return {"status":"current","version":installed}
        assets={x["name"]:x for x in meta.get("assets",[]) if x.get("name") in (ZIP_NAME,SIG_NAME)}
        for name,lim in ((ZIP_NAME,ZIP_LIMIT),(SIG_NAME,64)):
            size=assets.get(name,{}).get("size")
            if not isinstance(size,int) or not 0<size<=lim:
                raise UpdateError("Release is missing the signed PowerCell update files.")
        def fetch(name,limit):
            out=gh_bytes(["release","download",tag,"--repo",REPO,"--pattern",name,"--output","-"],limit)
            asset=assets[name]
            digest=asset.get("digest")
            if len(out)!=asset["size"] or (digest and digest!="sha256:"+sha256(out).hexdigest()):
                raise UpdateError("Downloaded file did not match the release.")
            return out
        bundle=fetch(ZIP_NAME,ZIP_LIMIT)
        sig=fetch(SIG_NAME,64)
        verify_bytes(bundle,sig)
        data=read_bundle(bundle,tag)
        if active(UNIT):
            raise UpdateError("Calibration is running. No files changed.")
        install(root,data)
        return {"status":"updated","version":tag.removeprefix("v")}
    except UpdateError as e:
        return {"status":"error","message":str(e)}
    except (OSError,KeyError,TypeError,ValueError,RuntimeError,subprocess.SubprocessError):
        return {"status":"error","message":"Could not complete the verified PowerCell update."}
    finally:
        LOCK.release()
