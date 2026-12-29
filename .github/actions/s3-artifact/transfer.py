"""Run-scoped private artifact transport. Credentials exist only in this step."""
import fnmatch
import glob
import hashlib
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import zipfile

env = os.environ


def check_name(name):
    if not name or name in (".", "..") or re.search(r'[\\/:*?"<>|\x00-\x1f]', name):
        raise ValueError("Invalid artifact name")
    return name


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def member_parts(name):
    parts = name.split("/")
    if any(part in ("", ".", "..") or ":" in part or "\\" in part for part in parts):
        raise ValueError("Unsafe or nonportable archive path")
    return parts


def walk_inputs(directory):
    def fail(error):
        raise error

    # Include directory entries so symlinks to directories are rejected too.
    for root, dirs, names in os.walk(directory, onerror=fail):
        for name in dirs + names:
            yield Path(root) / name


def files(paths):
    selected, roots = set(), []
    for line in paths.splitlines():
        if not line.strip():
            continue
        path = Path(os.path.abspath(line.strip()))
        if glob.has_magic(str(path.parent)):
            raise ValueError("Only filename globs are supported")
        wildcard = glob.has_magic(path.name)
        base = path if not wildcard and path.is_dir() else path.parent
        matched = False
        for item in base.glob(path.name) if wildcard else [path]:
            if item.is_symlink():
                raise ValueError("Symlink input is not allowed")
            for f in walk_inputs(item) if item.is_dir() else [item]:
                if f.is_symlink():
                    raise ValueError("Refusing symlink inside artifact")
                if not f.is_file() or any(p.startswith(".") for p in f.relative_to(base).parts):
                    continue
                if not f.resolve().is_relative_to(base.resolve()):
                    raise ValueError("File leaves artifact root")
                selected.add(f)
                matched = True
        if not matched:
            raise FileNotFoundError("No matching files for an artifact input")
        roots.append(base)
    if selected:
        root = Path(os.path.commonpath(roots))
        for f in sorted(selected):
            if f.suffix.lower() in (".key", ".p12", ".pfx", ".jks", ".keystore") or f.name in ("id_rsa", "id_ed25519"):
                raise ValueError("Unexpected key material")
            relative = f.relative_to(root).as_posix()
            member_parts(relative)
            yield f, relative


def require_new_object(params, **kwargs):
    # upload_file does not expose the conditional-write header in ExtraArgs.
    params["IfNoneMatch"] = "*"


def protect_writes(client):
    for operation in ("PutObject", "CompleteMultipartUpload"):
        client.meta.events.register("before-parameter-build.s3." + operation, require_new_object)


def upload(s3, bucket, prefix, tmp):
    name = check_name(env["ARTIFACT_NAME"])
    key = prefix + env["GITHUB_RUN_ATTEMPT"] + "/" + name + ".zip"
    days = int(env["ARTIFACT_DAYS"])
    if days not in (1, 3, 7, 14, 30, 90):
        raise ValueError("Unsupported retention period")
    level = int(env["ARTIFACT_LEVEL"])
    archive = tmp / "artifact.zip"
    method = zipfile.ZIP_DEFLATED if level else zipfile.ZIP_STORED
    with zipfile.ZipFile(archive, "w", method, compresslevel=level) as z:
        for f, relative in files(env["ARTIFACT_PATH"]):
            z.write(f, relative)
        if not z.namelist():
            raise FileNotFoundError("No matching artifact files")
    sha = digest(archive)
    metadata = {"sha256": sha, "revision": env["GITHUB_SHA"]}
    s3.upload_file(str(archive), bucket, key, ExtraArgs={
        "Metadata": metadata, "Tagging": f"retention={days}",
        "ServerSideEncryption": "AES256", "ChecksumAlgorithm": "SHA256",
    })
    with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        print("artifact-id=" + key, file=out)
        print("artifact-sha256=" + sha, file=out)
    print(f"Uploaded {key} (sha256 {sha})")


def keys(s3, bucket, prefix):
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        for item in page.get("Contents", []):
            yield item["Key"]


def select(objects, prefix, attempt, name, pattern, exact):
    # A publisher-only retry must use the earlier successful build from this run.
    chosen = {}
    for key in objects:
        match = re.fullmatch(re.escape(prefix) + r"([1-9][0-9]*)/([^/]+)\.zip", key)
        if not match or int(match[1]) > attempt:
            continue
        label = check_name(match[2])
        if exact and key != exact or name and label != name:
            continue
        if pattern and not fnmatch.fnmatchcase(label, pattern):
            continue
        chosen[label] = max(chosen.get(label, (0, "")), (int(match[1]), key))
    if not chosen:
        raise FileNotFoundError("No matching objects in this workflow run")
    return {label: pair[1] for label, pair in sorted(chosen.items())}


def extract(archive, root, written):
    if root.is_symlink():
        raise ValueError("Refusing symlink extraction root")
    root = root.resolve()
    with zipfile.ZipFile(archive) as z:
        if not z.infolist():
            raise ValueError("Empty artifact archive")
        for entry in z.infolist():
            # Producers write regular file entries only.
            if entry.is_dir() or (entry.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError("Unexpected archive entry type")
            parts = member_parts(entry.filename)
            target = root.joinpath(*parts)
            if target.resolve() != target or target in written:
                raise ValueError("Linked or duplicate output path")
            target.parent.mkdir(parents=True, exist_ok=True)
            with z.open(entry) as src, target.open("xb") as dst:
                shutil.copyfileobj(src, dst)
            written.add(target)


def download(s3, bucket, prefix, tmp):
    name, exact = env["ARTIFACT_NAME"], env["ARTIFACT_ID"]
    pattern = env["ARTIFACT_PATTERN"]
    expected = env["ARTIFACT_SHA256"]
    if pattern and not (name or exact or expected):
        candidates = keys(s3, bucket, prefix)
    else:
        # 按名称下载必须使用构建作业传递的原始键和摘要，重试时也不按名称搜索。
        if pattern or not exact or not re.fullmatch(r"[a-f0-9]{64}", expected):
            raise ValueError("Missing or invalid build outputs")
        candidates = [exact]
    objects = select(candidates, prefix, int(env["GITHUB_RUN_ATTEMPT"]), name, pattern, exact)
    dest = Path(env["ARTIFACT_PATH"])
    if dest.is_symlink():
        raise ValueError("Refusing symlink destination")
    dest = dest.resolve()
    if dest.exists():
        raise FileExistsError("Artifact destination already exists")
    flat = bool(name or exact or env["ARTIFACT_MERGE"].lower() == "true")
    dest.parent.mkdir(parents=True, exist_ok=True)
    # 在目标目录同一文件系统内暂存，全部验证成功后再一次性提交。
    with tempfile.TemporaryDirectory(dir=dest.parent) as folder:
        staged = Path(folder) / "output"
        written = set()
        for label, key in objects.items():
            archive = tmp / "artifact.zip"
            info = s3.head_object(Bucket=bucket, Key=key).get("Metadata") or {}
            if not re.fullmatch(r"[a-f0-9]{64}", info.get("sha256", "")):
                raise ValueError("Missing or invalid SHA-256 metadata")
            if info.get("revision") != env["GITHUB_SHA"]:
                raise ValueError("Artifact revision mismatch")
            if expected and info["sha256"] != expected:
                raise ValueError("Artifact digest differs from build output")
            s3.download_file(bucket, key, str(archive))
            if digest(archive) != (expected or info["sha256"]):
                raise ValueError("Artifact checksum mismatch")
            extract(archive, staged if flat else staged / label, written)
            print("Verified " + key)
        staged.rename(dest)


def main():
    operation = {"upload": upload, "download": download}.get(env["ARTIFACT_OP"])
    if operation is None:
        raise ValueError("Invalid artifact operation")
    sys.path.insert(0, env["ARTIFACT_LIB"])
    import boto3
    from botocore.config import Config
    if not all(env.get(k) for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")):
        raise ValueError("Missing temporary AWS credentials")
    s3 = boto3.client("s3", region_name=env["ARTIFACT_REGION"],
                      config=Config(retries={"mode": "standard", "max_attempts": 4}))
    protect_writes(s3)
    bucket = env["ARTIFACT_BUCKET"]
    prefix = "v1/" + env["GITHUB_REPOSITORY_ID"] + "/" + env["GITHUB_RUN_ID"] + "/"
    with tempfile.TemporaryDirectory(dir=env["RUNNER_TEMP"]) as folder:
        operation(s3, bucket, prefix, Path(folder))


if __name__ == "__main__":
    main()
