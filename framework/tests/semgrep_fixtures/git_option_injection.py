"""Fixture for rules/semgrep/git-option-injection.yml (run by `semgrep --test`).

Not a pytest module and never imported. Each `# ruleid:` line marks code the
rule must flag; each `# ok:` line marks code it must not flag.
"""

import asyncio
import subprocess

from git import Repo


def gitpython_unsafe_options(url, dest, repo):
    # ruleid: ci-framework.gitpython-unsafe-options-enabled
    Repo.clone_from(url, dest, allow_unsafe_options=True)
    # ruleid: ci-framework.gitpython-unsafe-options-enabled
    repo.remote().fetch(allow_unsafe_options=True)
    # ok: ci-framework.gitpython-unsafe-options-enabled
    Repo.clone_from(url, dest, allow_unsafe_options=False)
    # ok: ci-framework.gitpython-unsafe-options-enabled
    Repo.clone_from(url, dest)


def gitpython_unsafe_protocols(url, dest, repo):
    # ruleid: ci-framework.gitpython-unsafe-protocols-enabled
    Repo.clone_from(url, dest, allow_unsafe_protocols=True)
    # ruleid: ci-framework.gitpython-unsafe-protocols-enabled
    repo.remote().pull(allow_unsafe_protocols=True)
    # ok: ci-framework.gitpython-unsafe-protocols-enabled
    Repo.clone_from(url, dest, allow_unsafe_protocols=False)
    # ok: ci-framework.gitpython-unsafe-protocols-enabled
    Repo.clone_from(url, dest)


def ext_protocol():
    # ruleid: ci-framework.git-ext-protocol-enabled
    ext = "protocol.ext.allow=always"
    # ruleid: ci-framework.git-ext-protocol-enabled
    anyp = "protocol.allow=always"
    # ok: ci-framework.git-ext-protocol-enabled
    never = "protocol.ext.allow=never"
    # ok: ci-framework.git-ext-protocol-enabled
    user = "protocol.allow=user"
    return ext, anyp, never, user


def subprocess_git(ref, path):
    # ruleid: ci-framework.subprocess-git-nonliteral-arg-without-separator
    subprocess.run(["git", "checkout", ref])
    # ruleid: ci-framework.subprocess-git-nonliteral-arg-without-separator
    subprocess.check_output(["git", "log", f"{ref}~1"])
    # ruleid: ci-framework.subprocess-git-nonliteral-arg-without-separator
    subprocess.Popen(["git", "fetch", "origin", ref])
    # ok: ci-framework.subprocess-git-nonliteral-arg-without-separator
    subprocess.run(["git", "checkout", "--end-of-options", ref])
    # ok: ci-framework.subprocess-git-nonliteral-arg-without-separator
    subprocess.run(["git", "checkout", "main", "--", path])
    # ok: ci-framework.subprocess-git-nonliteral-arg-without-separator
    subprocess.run(["git", "status", "--porcelain"])
    # ok: ci-framework.subprocess-git-nonliteral-arg-without-separator
    subprocess.run(["echo", ref])
    # ruleid: ci-framework.subprocess-git-nonliteral-arg-without-separator
    subprocess.run(["git", "checkout", ref, "--", path])
    # ruleid: ci-framework.subprocess-git-nonliteral-arg-without-separator
    subprocess.run(["git", "checkout", "-" + ref])
    # ruleid: ci-framework.subprocess-git-nonliteral-arg-without-separator
    subprocess.run(("git", "checkout", ref))
    # ruleid: ci-framework.subprocess-git-nonliteral-arg-without-separator
    subprocess.run(args=["git", "checkout", ref], check=True)
    # ok: ci-framework.subprocess-git-nonliteral-arg-without-separator
    subprocess.run(("git", "checkout", "--end-of-options", ref))
    # ok: ci-framework.subprocess-git-nonliteral-arg-without-separator
    subprocess.run(args=["git", "checkout", "--end-of-options", ref], check=True)
    # ruleid: ci-framework.subprocess-git-nonliteral-arg-without-separator
    subprocess.run(args=("git", "checkout", ref), check=True)
    # ok: ci-framework.subprocess-git-nonliteral-arg-without-separator
    subprocess.run(args=("git", "checkout", "--end-of-options", ref), check=True)


async def asyncio_git(ref):
    # ruleid: ci-framework.subprocess-git-nonliteral-arg-without-separator
    await asyncio.create_subprocess_exec("git", "checkout", ref)
    # ruleid: ci-framework.subprocess-git-nonliteral-arg-without-separator
    await asyncio.create_subprocess_exec("git", "checkout", ref, "--")
    # ok: ci-framework.subprocess-git-nonliteral-arg-without-separator
    await asyncio.create_subprocess_exec("git", "checkout", "--end-of-options", ref)


def gitpython_cmd(repo, ref, path):
    # ruleid: ci-framework.gitpython-cmd-nonliteral-arg-without-separator
    repo.git.checkout(ref)
    # ruleid: ci-framework.gitpython-cmd-nonliteral-arg-without-separator
    repo.git.log("--oneline", f"{ref}~1")
    # ruleid: ci-framework.gitpython-cmd-nonliteral-arg-without-separator
    repo.git.checkout(ref, "--", path)
    # ruleid: ci-framework.gitpython-cmd-nonliteral-arg-without-separator
    repo.git.checkout("-" + ref)
    # ok: ci-framework.gitpython-cmd-nonliteral-arg-without-separator
    repo.git.checkout("--end-of-options", ref)
    # ok: ci-framework.gitpython-cmd-nonliteral-arg-without-separator
    repo.git.checkout("main", "--", path)
    # ok: ci-framework.gitpython-cmd-nonliteral-arg-without-separator
    repo.git.status("--porcelain")
