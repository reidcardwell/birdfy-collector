"""A Claude Code login on the same machine, run as `claude -p` in a throwaway folder."""

import asyncio
import json
import os
import shutil
import signal
import tempfile
from pathlib import Path

from birdfy_collector.ai.base import Provider, ProviderError

ENV_KEYS = ("PATH", "HOME", "USER", "LANG", "TMPDIR")


class ClaudeCLI(Provider):
    name = "claude-cli"

    async def _call(self, images, prompt):
        folder = Path(tempfile.mkdtemp(prefix="birdfy-ai-"))
        proc = None
        try:
            names = []
            for n, data in enumerate(images, 1):
                (folder / f"photo{n}.jpg").write_bytes(data)
                names.append(f"photo{n}.jpg")
            full = (prompt + "\n\nThe photos are files in the current folder. Read each one:\n"
                    + "\n".join(names))
            argv = ["claude", "-p", "--restricted", "--tools", "Read", "--strict-mcp-config",
                    "--no-session-persistence", "--output-format", "json", "--model", self.model]
            env = {k: os.environ[k] for k in ENV_KEYS if k in os.environ}
            try:
                proc = await asyncio.create_subprocess_exec(
                    *argv, cwd=folder, env=env, start_new_session=True,
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL)
            except OSError:
                raise ProviderError("could not run the `claude` program") from None
            out, _ = await proc.communicate(full.encode())
        finally:
            if proc is not None and proc.returncode is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
                await proc.wait()
            shutil.rmtree(folder, ignore_errors=True)
        if proc.returncode != 0:
            raise ProviderError(f"the `claude` program failed (exit {proc.returncode})")
        try:
            data = json.loads(out)
            failed, text = bool(data.get("is_error")), data.get("result")
        except (ValueError, AttributeError):
            raise ProviderError("the `claude` program sent something unreadable") from None
        if failed:
            raise ProviderError("the `claude` program reported an error")
        if not isinstance(text, str) or not text.strip():
            raise ProviderError("the `claude` program sent an empty answer")
        return text


def make(settings):
    return ClaudeCLI(settings.ai_model)
