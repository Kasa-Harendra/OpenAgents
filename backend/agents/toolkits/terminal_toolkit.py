import shlex
import subprocess
import platform
from pydantic import BaseModel, Field
from langchain.tools import BaseTool

class CommandSchema(BaseModel):
    commands: list = Field(..., description="A list of shell commands to execute.")

def _execute_commands(commands: list, posix: bool = True) -> str:
    """Execute a list of shell commands without invoking a subshell and combine their output."""
    results = []
    for cmd in commands:
        try:
            if isinstance(cmd, str):
                cmd = shlex.split(cmd, posix=posix)
            completed = subprocess.run(cmd, shell=False, capture_output=True, text=True)
            output = completed.stdout + completed.stderr
        except Exception as e:
            output = str(e)
        results.append(output)
    return "\n".join(results)


class RunWindowsCommandTool(BaseTool):
    name: str = "run_windows_command"
    description: str = "Executes one or more Windows shell commands (PowerShell or CMD) and returns their combined output."
    args_schema: type[BaseModel] = CommandSchema

    def _run(self, commands: list) -> str:
        return _execute_commands(commands, posix=False)


class RunLinuxCommandTool(BaseTool):
    name: str = "run_linux_command"
    description: str = "Executes one or more Linux shell commands and returns their combined output.\n- Use `pip3` for python"
    args_schema: type[BaseModel] = CommandSchema

    def _run(self, commands: list) -> str:
        return _execute_commands(commands, posix=True)


class RunMacOSCommandTool(BaseTool):
    name: str = "run_macos_command"
    description: str = "Executes one or more macOS shell commands (zsh/bash) and returns their combined output.\n- Use `pip3` or `python3` for Python"
    args_schema: type[BaseModel] = CommandSchema

    def _run(self, commands: list) -> str:
        return _execute_commands(commands, posix=True)

class ReadFileSchema(BaseModel):
    file_name: str = Field(..., description="The name of the file to read.")

class ReadFileTool(BaseTool):
    name: str = "read_file"
    description: str = "Reads the contents of a file and returns it as a string."
    args_schema: type[BaseModel] = ReadFileSchema

    def _run(self, file_name: str) -> str:
        with open(file_name, 'r') as f:
            return f.read()

from langchain_core.tools import BaseToolkit
from typing import List

class TerminalToolkit(BaseToolkit):
    def get_tools(self) -> List[BaseTool]:
        system = platform.system()
        if system == "Windows":
            return [RunWindowsCommandTool(), ReadFileTool()]
        if system == "Darwin":
            return [RunMacOSCommandTool(), ReadFileTool()]
        return [RunLinuxCommandTool(), ReadFileTool()]
