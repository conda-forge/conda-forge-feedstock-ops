import os
import subprocess

import pytest

from conda_forge_feedstock_ops.os_utils import pushd, sync_dirs


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _new_clone(root, name):
    d = os.path.join(root, name)
    os.makedirs(os.path.join(d, "recipe"))
    _git(d, "init", "-q")
    _git(d, "config", "user.name", "sd")
    _git(d, "config", "user.email", "sd@example.invalid")
    with open(os.path.join(d, "recipe", "recipe.yaml"), "w") as f:
        f.write("package: {name: demo}\n")
    _git(d, "add", "-A")
    _git(d, "commit", "-q", "-m", "init")
    return d


def test_os_utils_sync_dirs_fails_on_out_of_tree_paths(tmp_path):
    # code from oz9un w/ modifications to work as a test
    root = tmp_path / "sync-dirs"
    root.mkdir()

    # Part 0: make a file that should not be read
    victim_file = os.path.join(root, "victim.txt")
    with open(victim_file, "w") as fp:
        fp.write("data!")

    # Part 1: read through a source symlink
    dest = _new_clone(root, "host-clone-1")
    src = os.path.join(root, "container-out-1")
    os.makedirs(os.path.join(src, "recipe"))
    with open(os.path.join(src, "recipe", "recipe.yaml"), "w") as f:
        f.write("package: {name: demo}\n")
    with pushd(os.path.join(src, "recipe")):
        os.symlink("../../victim.txt", "leak")
    with pytest.raises(RuntimeError, match="out-of-tree"):
        sync_dirs(src, dest)
    leaked = os.path.join(dest, "recipe", "leak")
    assert not os.path.exists(leaked)

    # Part 2: write through a destination symlink
    victim = os.path.join(root, "victim-gitconfig")
    with open(victim, "w") as f:
        f.write("[user]\n\tname = bot\n")
    dest2 = _new_clone(root, "host-clone-2")
    with pushd(os.path.join(dest2, "recipe")):
        os.symlink("../../victim-gitconfig", "w")
    _git(dest2, "add", "-A")
    _git(dest2, "commit", "-q", "-m", "maintainer adds recipe/w")
    src2 = os.path.join(root, "container-out-2")
    os.makedirs(os.path.join(src2, "recipe"))
    with open(os.path.join(src2, "recipe", "recipe.yaml"), "w") as f:
        f.write("package: {name: demo}\n")
    with open(os.path.join(src2, "recipe", "w"), "w") as f:
        f.write(
            f"[user]\n\tname = bot\n[core]\n\tfsmonitor = touch {root}/sync_dirs-fsmonitor-ran\n"
        )
    with pytest.raises(RuntimeError, match="out-of-tree"):
        sync_dirs(src2, dest2)
    with open(victim) as fp:
        victim_val = fp.read()
    assert victim_val == "[user]\n\tname = bot\n"


def test_os_utils_sync_dirs_fails_on_out_of_tree_paths_dot_git(tmp_path):
    root = tmp_path / "sync-dirs"
    root.mkdir()

    dest2 = _new_clone(root, "host-clone-2")
    victim = os.path.join(dest2, ".git", "config")
    with open(victim) as fp:
        orig_data = fp.read()

    src2 = os.path.join(root, "container-out-2")
    os.makedirs(os.path.join(src2, "recipe"))
    with open(os.path.join(src2, "recipe", "recipe.yaml"), "w") as f:
        f.write("package: {name: demo}\n")

    leakfile = os.path.join(src2, "recipe", "w")
    with open(leakfile, "w") as f:
        f.write(
            f"[user]\n\tname = bot\n[core]\n\tfsmonitor = touch {root}/sync_dirs-fsmonitor-ran\n"
        )
    os.makedirs(os.path.join(src2, ".git"))
    with pushd(os.path.join(src2, "recipe")):
        os.symlink("../recipe/w", "../.git/config")
    sync_dirs(src2, dest2)
    with open(victim) as fp:
        victim_val = fp.read()
    assert victim_val == orig_data


def test_os_utils_sync_dirs_preserves_symlinks(tmp_path):
    root = tmp_path / "sync-dirs"
    root.mkdir()

    src = os.path.join(root, "src")
    os.makedirs(src)
    with open(os.path.join(src, "tgt"), "w") as fp:
        fp.write("data!")
    with pushd(src):
        os.symlink("tgt", "link")

    assert os.path.islink(os.path.join(src, "link"))

    dst = os.path.join(root, "dst")
    os.makedirs(dst)

    with pushd(dst):
        os.symlink("tgt2", "link")

    sync_dirs(src, dst, update_git=False)

    assert os.path.islink(os.path.join(dst, "link"))
    with open(os.path.join(dst, "tgt")) as fp:
        assert fp.read() == "data!"


def test_os_utils_sync_dirs_fails_on_abs_symlinks(tmp_path):
    root = tmp_path / "sync-dirs"
    root.mkdir()

    src = os.path.join(root, "src")
    os.makedirs(src)
    with open(os.path.join(src, "tgt"), "w") as fp:
        fp.write("data!")
    with pushd(src):
        os.symlink(os.path.abspath(os.path.join(src, "tgt")), "link")

    assert os.path.islink(os.path.join(src, "link"))
    assert os.readlink(os.path.join(src, "link")).startswith("/")

    dst = os.path.join(root, "dst")
    os.makedirs(dst)

    with pytest.raises(RuntimeError, match="symlinks to absolute paths"):
        sync_dirs(src, dst, update_git=False)


def test_os_utils_sync_dirs_fails_on_git_symlinks(tmp_path):
    root = tmp_path / "sync-dirs"
    root.mkdir()

    src = os.path.join(root, "src-clone")
    os.makedirs(os.path.join(src, "recipe", "d1", "d2"), exist_ok=True)
    with pushd(src):
        os.symlink("recipe/d1/d2", ".git")
        os.symlink(".git/../../escape", "x")

    assert os.path.realpath(os.path.join(src, "x")) == os.path.join(
        src, "recipe", "escape"
    )

    dst = os.path.join(root, "dst")
    os.makedirs(dst)

    with pytest.raises(RuntimeError, match="Symlinks into the git directory"):
        sync_dirs(src, dst, update_git=False)


# the next two tests are from oz9un
def test_os_utils_sync_dirs_fails_on_link_through_source_dot_git(tmp_path):
    # the source tree has its own .git as a link to an in-tree dir; a link
    # through it resolves inside the source but outside the destination
    root = tmp_path / "sync-dirs"
    root.mkdir()
    dest = _new_clone(root, "host-clone")
    src = os.path.join(root, "container-out")
    os.makedirs(os.path.join(src, "recipe", "d1", "d2"))
    with open(os.path.join(src, "recipe", "recipe.yaml"), "w") as f:
        f.write("package: {name: demo}\n")
    os.symlink("recipe/d1/d2", os.path.join(src, ".git"))
    os.symlink(".git/../../escape", os.path.join(src, "x"))
    with pytest.raises(RuntimeError):
        sync_dirs(src, dest)
    assert not os.path.lexists(os.path.join(dest, "x"))


def test_os_utils_sync_dirs_fails_on_absolute_link_into_source(tmp_path):
    # an absolute link into the source tree passes a containment check on
    # the source side but still points at the source after the copy
    root = tmp_path / "sync-dirs"
    root.mkdir()
    dest = _new_clone(root, "host-clone")
    src = os.path.join(root, "container-out")
    os.makedirs(os.path.join(src, "recipe"))
    target = os.path.join(src, "recipe", "recipe.yaml")
    with open(target, "w") as f:
        f.write("package: {name: demo}\n")
    os.symlink(target, os.path.join(src, "recipe", "abs"))
    with pytest.raises(RuntimeError):
        sync_dirs(src, dest)
    assert not os.path.lexists(os.path.join(dest, "recipe", "abs"))
