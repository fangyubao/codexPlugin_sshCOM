"""Run from the plugin root with python -m integration.example. Discovery only."""

import os

from integration.remote_agent import Agent


def main():
    client = Agent(int(os.environ["RDA_PORT"]), os.environ["RDA_TOKEN"])
    for d in client.devices():
        print(repr(d.device_id), repr(d.name), d.kind, "connected" if d.session_id else "offline",
              "active" if d.active else "", "checked" if d.selected else "")


if __name__ == "__main__":
    main()
