"""Entry point: `python -m host` starts the MCP server on stdio."""
from .daemon import main

if __name__ == "__main__":
    main()
