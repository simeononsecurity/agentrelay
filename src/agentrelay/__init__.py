"""AgentRelay distributes bounded coding jobs across model endpoints."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("agentrelay")
except PackageNotFoundError:  # Running directly from a source archive without installation.
    import tomllib
    from pathlib import Path

    __version__ = tomllib.loads((Path(__file__).parents[2] / "pyproject.toml").read_text())[
        "project"
    ]["version"]

USER_AGENT = f"AgentRelay/{__version__}"
