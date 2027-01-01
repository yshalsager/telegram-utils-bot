import asyncio
import logging
from asyncio.subprocess import PIPE, Process
from collections.abc import AsyncGenerator
from contextlib import aclosing, suppress
from html import escape
from os import getpgid, killpg, setsid
from shlex import split as shlex_split
from signal import SIGKILL
from typing import Any

import regex as re

from src import TMP_DIR
from src.utils.i18n import t

MAX_MESSAGE_LENGTH = 4000  # Max is 4096 but we leave some buffer for formatting
TIMEOUT_SECONDS = 60 * 10  # 10 minutes timeout for user commands
TIMEOUT_BYPASS_SECONDS = 60 * 60  # 1 hour timeout for exempt users
ADMIN_TIMEOUT_SECONDS = 60 * 60 * 6  # 6 hours timeout for admin commands
ANSI_ESCAPE = re.compile(r'\x1b(?:\[[0-?]*[ -/]*[@-~]|[@-_])')

logger = logging.getLogger(__name__)


def format_pre_block(text: str, max_length: int = MAX_MESSAGE_LENGTH, *, tail: bool = False) -> str:
    text = escape(text)
    limit = max(0, max_length - len('<pre></pre>'))
    if len(text) > limit:
        text = text[-limit:] if tail else text[:limit]
    return f'<pre>{text}</pre>'


async def read_stream(stream: asyncio.StreamReader | None) -> AsyncGenerator[str]:
    if stream is None:
        return
    while True:
        data = await stream.read(4096)
        if not data:
            break
        yield data.decode('utf-8', errors='replace')


async def run_subprocess_shell(
    cmd: str, timeout: int = TIMEOUT_SECONDS, **kwargs: Any
) -> AsyncGenerator[tuple[str, int | None]]:
    process: Process = await asyncio.create_subprocess_shell(  # noqa: S604
        cmd,
        stdout=PIPE,
        stderr=PIPE,
        shell=True,
        preexec_fn=setsid,
        cwd=kwargs.pop('cwd', TMP_DIR),
        **kwargs,
    )
    async with aclosing(_run_subprocess(process, cmd, timeout=timeout)) as output:
        async for line in output:
            yield line


async def run_subprocess_exec(
    cmd: str, timeout: int = TIMEOUT_SECONDS, **kwargs: Any
) -> AsyncGenerator[tuple[str, int | None]]:
    args = shlex_split(cmd)
    process: Process = await asyncio.create_subprocess_exec(
        *args, stdout=PIPE, stderr=PIPE, preexec_fn=setsid, cwd=kwargs.pop('cwd', TMP_DIR), **kwargs
    )
    async with aclosing(_run_subprocess(process, cmd, timeout=timeout)) as output:
        async for line in output:
            yield line


async def _run_subprocess(  # noqa: C901, PLR0912
    process: Process, cmd: str, timeout: int = TIMEOUT_SECONDS
) -> AsyncGenerator[tuple[str, int | None]]:
    output = ''
    return_code = None
    deadline = asyncio.get_running_loop().time() + timeout
    process_task = asyncio.create_task(process.wait(), name='process')
    stdout_reader = read_stream(process.stdout)
    stderr_reader = read_stream(process.stderr)

    pending: dict[str, asyncio.Task] = {
        'stdout': asyncio.create_task(stdout_reader.__anext__(), name='stdout'),
        'stderr': asyncio.create_task(stderr_reader.__anext__(), name='stderr'),
    }
    try:
        while pending or not process_task.done():
            timeout_left = deadline - asyncio.get_running_loop().time()
            if timeout_left <= 0:
                raise TimeoutError
            done, _ = await asyncio.wait(
                [*list(pending.values()), process_task],
                timeout=timeout_left,
                return_when=asyncio.FIRST_COMPLETED,
            )

            for task in done:
                if task.get_name() in ('stdout', 'stderr'):
                    try:
                        output = (output + ANSI_ESCAPE.sub('', str(task.result())))[
                            -MAX_MESSAGE_LENGTH:
                        ]
                        yield output, None
                        pending[task.get_name()] = asyncio.create_task(
                            (
                                stdout_reader if task.get_name() == 'stdout' else stderr_reader
                            ).__anext__(),
                            name=task.get_name(),
                        )
                    except StopAsyncIteration:
                        pending.pop(task.get_name(), None)
                elif task.get_name() == 'process':
                    return_code = task.result()

            if not done:  # Timeout occurred
                raise TimeoutError
            if not process_task.done() and asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError

    except StopAsyncIteration:
        pass

    except TimeoutError:
        logger.info(f'Timeout while running command: {cmd}')
        output += f'\n{t("process_timed_out_after", timeout=timeout)}\n'
        yield output, None

    except Exception as err:  # noqa: BLE001
        logger.error(f'Error while running command: {cmd}')
        output += f'\n{t("an_error_occurred", error=err)}\n'
        yield output, None

    finally:
        for task in [*list(pending.values()), process_task]:
            if not task.done():
                task.cancel()
        if process.returncode is None:
            with suppress(ProcessLookupError):
                pgid = getpgid(process.pid)
                killpg(pgid, SIGKILL)
            # Waiting alone can hang when a pipe is full and its reader was cancelled.
            await process.communicate()

    if return_code is not None:
        yield output, return_code


async def run_command(
    command: str, timeout: int = TIMEOUT_SECONDS, **kwargs: Any
) -> tuple[str, int]:
    args = shlex_split(command)
    process = await asyncio.create_subprocess_exec(
        *args, stdout=PIPE, stderr=PIPE, cwd=kwargs.pop('cwd', TMP_DIR), **kwargs
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except (TimeoutError, asyncio.CancelledError) as error:
        with suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        if isinstance(error, asyncio.CancelledError):
            raise
        return t('process_timed_out'), -1
    output = (stdout + stderr).decode('utf-8', errors='replace').strip()
    return output, (process.returncode or 0)
