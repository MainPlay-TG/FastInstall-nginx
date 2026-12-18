#!/usr/bin/env python3
"""Install the repository's NGINX configuration on Debian/Ubuntu."""

from __future__ import annotations

import base64
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path, PurePosixPath
from urllib.parse import quote

import requests


REPOSITORY = "MainPlay-TG/FastInstall-nginx"
API = f"https://api.github.com/repos/{REPOSITORY}"
NGINX_CONFIG = Path("/etc/nginx")
KEYRING_PATH = Path("/usr/share/keyrings/nginx-archive-keyring.gpg")
REQUEST_TIMEOUT = 30


def api_get(url: str) -> dict:
    response = requests.get(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "FastInstall-nginx",
        },
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()
    return response.json()


def repository_info() -> tuple[str, str]:
    info = api_get(API)
    branch = info["default_branch"]
    commit = api_get(f"{API}/commits/{quote(branch, safe='')}")
    tree_sha = commit["commit"]["tree"]["sha"]
    tree = api_get(f"{API}/git/trees/{tree_sha}?recursive=1")
    if tree.get("truncated"):
        raise RuntimeError("GitHub вернул неполное дерево репозитория")
    return branch, tree["tree"]


def get_file(path: str, branch: str) -> bytes:
    url = f"{API}/contents/{quote(path, safe='/')}?ref={quote(branch, safe='')}"
    item = api_get(url)
    if item.get("type") != "file" or item.get("encoding") != "base64":
        raise RuntimeError(f"Не удалось получить файл {path} через GitHub API")
    encoded = re.sub(r"\s+", "", item["content"])
    return base64.b64decode(encoded, validate=True)


def read_os_release() -> dict[str, str]:
    values: dict[str, str] = {}
    for line in Path("/etc/os-release").read_text(encoding="utf-8").splitlines():
        if "=" not in line or line.startswith("#"):
            continue
        key, value = line.split("=", 1)
        values[key] = value.strip().strip('"').strip("'")
    return values


def distro_repository() -> tuple[str, str]:
    release = read_os_release()
    distro_id = release.get("ID", "").lower()
    id_like = release.get("ID_LIKE", "").lower().split()

    if distro_id == "ubuntu" or "ubuntu" in id_like:
        distribution = "ubuntu"
        codename = release.get("UBUNTU_CODENAME") or release.get("VERSION_CODENAME")
    elif distro_id == "debian" or "debian" in id_like:
        distribution = "debian"
        codename = release.get("VERSION_CODENAME")
    else:
        raise RuntimeError(
            f"Неподдерживаемый дистрибутив: {distro_id or 'unknown'}. "
            "Поддерживаются Debian и Ubuntu."
        )

    if not codename:
        raise RuntimeError("Не удалось определить codename дистрибутива")
    return distribution, codename


def run(*command: str) -> None:
    print("+", " ".join(command), flush=True)
    subprocess.run(command, check=True)


def configure_repository(branch: str) -> None:
    distribution, codename = distro_repository()

    KEYRING_PATH.parent.mkdir(parents=True, exist_ok=True)
    KEYRING_PATH.write_bytes(get_file("nginx-archive-keyring.gpg", branch))
    KEYRING_PATH.chmod(0o644)

    source = get_file("nginx.list", branch).decode("utf-8")
    source = re.sub(
        r"(packages/mainline/)(?:debian|ubuntu)\s+\S+",
        rf"\g<1>{distribution} {codename}",
        source,
    )
    source_path = Path("/etc/apt/sources.list.d/nginx.list")
    source_path.write_text(source, encoding="utf-8")
    source_path.chmod(0o644)

    pin = get_file("99nginx", branch).decode("utf-8")
    preferences = Path("/etc/apt/preferences.d/99nginx")
    preferences.write_text(pin, encoding="utf-8")
    preferences.chmod(0o644)


def install_packages(branch: str) -> None:
    package_spec = get_file("installed.txt", branch).decode("utf-8")
    groups: list[list[str]] = []
    current: list[str] = []

    for raw_line in package_spec.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#"):
            if current:
                groups.append(current)
                current = []
            continue
        current.extend(line.split())

    if current:
        groups.append(current)

    if not groups:
        raise RuntimeError("installed.txt не содержит пакетов для установки")

    run("apt-get", "update")
    for packages in groups:
        run("apt-get", "install", "-y", "--no-install-recommends", *packages)


def safe_config_path(relative: str) -> PurePosixPath:
    path = PurePosixPath(relative)
    if path.is_absolute() or not path.parts or any(part in ("", ".", "..") for part in path.parts):
        raise RuntimeError(f"Небезопасный путь в дереве конфигурации: {relative!r}")
    return path


def prepare_empty_directories(config_files: dict[str, bytes]) -> None:
    text = "\n".join(
        content.decode("utf-8", errors="replace")
        for content in config_files.values()
    )
    directories: set[Path] = set()

    for match in re.finditer(r"^\s*state_path\s+([^;]+);", text, re.MULTILINE):
        value = match.group(1).strip()
        if "$" not in value:
            directories.add(Path(value))

    if re.search(r"^\s*root\s+/home/nginx/\$server_name\s*;", text, re.MULTILINE):
        names = set(re.findall(r"^\s*server_name\s+([^;]+);", text, re.MULTILINE))
        for value in names:
            for name in value.split():
                if name != "_" and "$" not in name:
                    directories.add(Path("/home/nginx") / name)
        directories.add(Path("/home/nginx/default"))

    for match in re.finditer(r"^\s*root\s+([^;]+);", text, re.MULTILINE):
        value = match.group(1).strip()
        if "$" not in value:
            directories.add(Path(value))

    for directory in sorted(directories):
        directory.mkdir(parents=True, exist_ok=True)


def replace_configuration(branch: str, tree: list[dict]) -> None:
    config_entries = [
        item for item in tree
        if item.get("type") == "blob" and item["path"].startswith("conf/")
    ]
    if not config_entries:
        raise RuntimeError("В репозитории не найдены файлы каталога conf/")

    config_files: dict[str, bytes] = {}
    for item in config_entries:
        relative = safe_config_path(item["path"][len("conf/"):])
        config_files[relative.as_posix()] = get_file(item["path"], branch)

    NGINX_CONFIG.mkdir(parents=True, exist_ok=True)

    # Содержимое modules принадлежит пакетам NGINX — его не трогаем.
    for child in NGINX_CONFIG.iterdir():
        if child.name == "modules":
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()

    for relative, content in config_files.items():
        target = NGINX_CONFIG.joinpath(*safe_config_path(relative).parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)

        entry = next(item for item in config_entries if item["path"][len("conf/"):] == relative)
        mode = int(entry.get("mode", "100644"), 8) & 0o777
        target.chmod(mode or 0o644)

    # Git не хранит пустые каталоги. Создаём каталоги, на которые ссылается конфиг.
    prepare_empty_directories(config_files)


def main() -> int:
    if os.geteuid() != 0:
        print("Запусти скрипт от root: sudo python3 install.py", file=sys.stderr)
        return 1

    try:
        branch, tree = repository_info()
        configure_repository(branch)
        install_packages(branch)
        replace_configuration(branch, tree)
    except requests.RequestException as error:
        print(f"Ошибка обращения к GitHub API: {error}", file=sys.stderr)
        return 1
    except (OSError, KeyError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"Установка не выполнена: {error}", file=sys.stderr)
        return 1

    print("NGINX и конфигурация успешно установлены.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
