"""Text-only ChatGPT subscription client for memU's background LLM profiles."""

import asyncio
import os
import signal
import tempfile
from contextlib import suppress
from pathlib import Path

from nerve.config import CodexConfig


class CodexMemoryClient:
    embed_model = ""

    def __init__(self, codex: CodexConfig, model: str):
        self.codex = codex
        self.chat_model = model

    async def chat(self, prompt: str, *, system_prompt=None, **kwargs):
        with tempfile.TemporaryDirectory(prefix="nerve-memory-") as directory:
            output = Path(directory) / "answer"
            command = [
                self.codex.bin_path, "exec", "--ignore-user-config", "--ephemeral",
                "--skip-git-repo-check", "--sandbox", "read-only",
                "--disable", "shell_tool", "--disable", "unified_exec",
                "-c", 'web_search="disabled"', "-c", 'forced_login_method="chatgpt"',
                "--model", self.chat_model, "--output-last-message", str(output), "-",
            ]
            allow_env = ("HOME", "PATH", "SSL_CERT_FILE", "HTTPS_PROXY", "NO_PROXY")
            env = {name: os.environ[name] for name in allow_env if name in os.environ}
            env["CODEX_HOME"] = str(Path(self.codex.home_dir).expanduser())
            process = await asyncio.create_subprocess_exec(
                *command, cwd=directory, env=env, stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
            try:
                message = "\n\n".join(filter(None, (system_prompt, prompt)))
                await asyncio.wait_for(process.communicate(message.encode()), timeout=120)
            finally:
                if process.returncode is None:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                    await process.wait()
            if process.returncode or not output.is_file():
                raise RuntimeError("Codex memory request failed; check the model and Codex ChatGPT login")
            return output.read_text().strip(), None

    def complete(self, prompt: str) -> str:
        # memU's date and knowledge filters run synchronously on a worker thread.
        text, _ = asyncio.run(self.chat(prompt))
        return text

    async def summarize(self, text: str, *, system_prompt=None, **kwargs):
        return await self.chat(text, system_prompt=system_prompt or "Summarize in one short paragraph.")
