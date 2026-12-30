"""在新加坡私有桶交接本仓库的三份正式发行附件。"""
import base64
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
import zipfile

# 使用 -I 启动，校验规则只从当前检出的发行脚本加载。
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
import publish_fuwu_release as release

env = os.environ
# 以桶名原始字节的摘要锁定已批准的目标，公开仓库不包含桶名和账号。
BUCKET_SHA256 = "5704038f0cf1b9071b2bf1e656d256be9b7ff184fc8dd16f3e1532dbd705ac18"
REGION = "ap-southeast-1"
UPLOAD_ACL = "bucket-owner-full-control"
NAME = f"{release.PROJECT}-release"
WORKFLOW = f"{release.REPOSITORY}/.github/workflows/fuwu-release.yml@refs/heads/main"
JOBS = {"upload": "release-frontend", "download": "publish"}


def check_version_id(value):
    # S3 未启用版本控制或暂停版本控制时可能返回空值或 null。
    if not isinstance(value, str) or value.lower() == "null" or not re.fullmatch(r"[!-~]{1,1024}", value):
        raise ValueError("缺少有效的对象版本号")
    return value


def object_key():
    operation = env.get("ARTIFACT_OP")
    if operation not in JOBS:
        raise ValueError("Invalid artifact operation")
    if (
        env.get("GITHUB_REPOSITORY") != release.REPOSITORY
        or env.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
        or env.get("GITHUB_REF") != "refs/heads/main"
        or env.get("GITHUB_WORKFLOW_REF") != WORKFLOW
        or env.get("GITHUB_JOB") != JOBS[operation]
        or not release.REVISION.fullmatch(env.get("GITHUB_SHA", ""))
        or not release.VERSION.fullmatch(env.get("ARTIFACT_VERSION", ""))
    ):
        raise ValueError("只允许组织仓库 main 分支的正式发行工作流")
    if (
        env.get("ARTIFACT_REGION") != REGION
        or hashlib.sha256(env.get("ARTIFACT_BUCKET", "").encode()).hexdigest() != BUCKET_SHA256
    ):
        raise ValueError("发行桶或区域与已批准的新加坡目标不匹配")
    repo, run, attempt = (env.get(k, "") for k in ("GITHUB_REPOSITORY_ID", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"))
    if not all(re.fullmatch(r"[1-9][0-9]*", n) for n in (repo, run, attempt)):
        raise ValueError("仓库、运行或尝试编号无效")
    prefix = f"{release.PROJECT}/v1/{repo}/{run}/"
    if operation == "upload":
        return f"{prefix}{attempt}/{NAME}.zip"

    # 仅重试发布时，允许同一次运行内更早的构建。禁止按前缀列举或改取最新版。
    key = env.get("ARTIFACT_ID", "")
    match = re.fullmatch(re.escape(prefix) + r"([1-9][0-9]*)/" + re.escape(NAME) + r"\.zip", key)
    if not match or int(match[1]) > int(attempt) or not re.fullmatch(r"[a-f0-9]{64}", env.get("ARTIFACT_SHA256", "")):
        raise ValueError("构建输出缺失或不属于本次发行")
    check_version_id(env.get("ARTIFACT_VERSION_ID"))
    return key


def check_directory(directory):
    if directory.is_symlink():
        raise ValueError("发行目录不能是符号链接")
    if env["ARTIFACT_OP"] == "download":
        if directory.exists():
            raise FileExistsError("发行目标目录已存在")
        return
    files = list(directory.iterdir())
    for item in files:
        info = item.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("发行目录只接受独立的普通文件")
    identities = release.validate_artifacts(directory, env["ARTIFACT_VERSION"], env["GITHUB_SHA"])
    if {p.name for p in files} != identities.keys():
        raise ValueError("发行目录只能包含已核对的三份附件")
    return identities


def preflight():
    """先核对输入，再给当前 OIDC 会话生成仅限一个对象的策略。"""
    key = object_key()
    check_directory(Path(env["RUNNER_TEMP"]) / NAME)
    scope = {"Effect": "Allow", "Resource": f"arn:aws:s3:::{env['ARTIFACT_BUCKET']}/{key}"}
    if env["ARTIFACT_OP"] == "upload":
        # ACL 条件只适用于写入和设置对象权限，打标签单独限定在同一个键。
        statements = [
            {**scope, "Action": ["s3:PutObject", "s3:PutObjectAcl"],
             "Condition": {"StringEquals": {"s3:x-amz-acl": UPLOAD_ACL}}},
            {**scope, "Action": ["s3:PutObjectTagging"]},
        ]
    else:
        statements = [
            {**scope, "Action": ["s3:GetObjectVersion"],
             "Condition": {"StringEquals": {"s3:VersionId": env["ARTIFACT_VERSION_ID"]}}},
        ]
    policy = {"Version": "2012-10-17", "Statement": statements}
    with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        print("session-policy=" + json.dumps(policy, separators=(",", ":")), file=out)


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def upload(directory, key, archive, identities):
    # 只封装校验过的文件，避免目录中的配置、日志或其他文件被带入共享桶。
    with zipfile.ZipFile(archive, "x", zipfile.ZIP_STORED) as bundle:
        for name, (size, expected) in sorted(identities.items()):
            source = directory / name
            with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW), "rb") as data:
                info = os.fstat(data.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size != size:
                    raise ValueError("发行附件类型或大小异常")
                with bundle.open(name, "w", force_zip64=True) as target:
                    checksum = hashlib.sha256()
                    while chunk := data.read(1024 * 1024):
                        checksum.update(chunk)
                        target.write(chunk)
                if checksum.hexdigest() != expected:
                    raise ValueError("附件在校验后发生变化")
    sha = digest(archive)
    # 发行 ZIP 只执行单次条件写入，不创建分段或覆盖同名对象。
    with archive.open("rb") as body:
        result = s3_client().put_object(
            Bucket=env["ARTIFACT_BUCKET"], Key=key, Body=body, IfNoneMatch="*", ACL=UPLOAD_ACL,
            ChecksumSHA256=base64.b64encode(bytes.fromhex(sha)).decode("ascii"),
            Metadata={"sha256": sha, "revision": env["GITHUB_SHA"]},
            Tagging="retention=7", ServerSideEncryption="AES256",
        )
    version_id = check_version_id(result.get("VersionId"))
    with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        print("artifact-id=" + key, file=out)
        print("artifact-sha256=" + sha, file=out)
        print("artifact-version-id=" + version_id, file=out)
    print(f"Uploaded {key} (sha256 {sha})")


def extract(archive, staged):
    version = env["ARTIFACT_VERSION"]
    allowed = {"manifest.json", "SHA256SUMS", f"{release.PROJECT}-python-{version}.tar.gz"}
    staged.mkdir()
    with zipfile.ZipFile(archive) as bundle:
        for entry in bundle.infolist():
            if (
                entry.filename not in allowed or entry.orig_filename != entry.filename
                or stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG)
                or entry.compress_type != zipfile.ZIP_STORED
            ):
                raise ValueError("发行 ZIP 含非预期、重复或非普通文件")
            allowed.remove(entry.filename)
            with bundle.open(entry) as src, (staged / entry.filename).open("xb") as dst:
                shutil.copyfileobj(src, dst)
    if allowed:
        raise ValueError("发行 ZIP 缺少附件")
    release.validate_artifacts(staged, version, env["GITHUB_SHA"])


def download(directory, key, archive):
    expected = env["ARTIFACT_SHA256"]
    version_id = env["ARTIFACT_VERSION_ID"]
    response = s3_client().get_object(Bucket=env["ARTIFACT_BUCKET"], Key=key, VersionId=version_id)
    with closing(response["Body"]) as source:
        metadata = response.get("Metadata") or {}
        if response.get("VersionId") != version_id or metadata.get("revision") != env["GITHUB_SHA"]:
            raise ValueError("对象版本或构建提交不匹配")
        if metadata.get("sha256") != expected:
            raise ValueError("对象摘要与构建输出不匹配")
        with archive.open("xb") as target:
            shutil.copyfileobj(source, target)
    if archive.stat().st_size != response["ContentLength"] or digest(archive) != expected:
        raise ValueError("下载长度或 SHA-256 不匹配")
    staged = archive.parent / "output"
    extract(archive, staged)
    check_directory(directory)
    staged.rename(directory)
    print(f"Verified {key} (sha256 {expected})")


def s3_client():
    if not all(env.get(k) for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")):
        raise ValueError("缺少 OIDC 临时凭据")
    sys.path.insert(0, env["ARTIFACT_LIB"])
    import boto3
    from botocore.config import Config

    return boto3.client("s3", region_name=REGION, config=Config(retries={"mode": "standard", "max_attempts": 4}))


def main():
    key = object_key()
    directory = Path(env["RUNNER_TEMP"]) / NAME
    identities = check_directory(directory)
    with tempfile.TemporaryDirectory(dir=directory.parent) as folder:
        archive = Path(folder) / "artifact.zip"
        if env["ARTIFACT_OP"] == "upload":
            upload(directory, key, archive, identities)
        else:
            download(directory, key, archive)


if __name__ == "__main__":
    if sys.argv[1:] == ["--preflight"]:
        preflight()
    elif not sys.argv[1:]:
        main()
    else:
        raise SystemExit("未知制品交接参数")
