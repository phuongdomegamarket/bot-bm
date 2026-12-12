"""Start Streamlit with the main-thread event loop required by Python 3.14."""

import asyncio
import sys
from pathlib import Path


def main() -> None:
    # Streamlit replaces Proactor with Selector later, discarding any existing
    # main-thread loop on Python 3.14. Select its policy before creating ours.
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())

    from streamlit.web import cli as streamlit_cli

    app = Path(__file__).with_name("main.py")
    sys.argv = [
        "streamlit",
        "run",
        str(app),
        "--server.headless=true",
        "--browser.gatherUsageStats=false",
        *sys.argv[1:],
    ]
    streamlit_cli.main()


if __name__ == "__main__":
    main()
