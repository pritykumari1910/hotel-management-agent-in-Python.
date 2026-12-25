# Hotel Management Agent

# hotel-management-agent-in-Python.

A Python event-driven automation agent for the Azzurro Hotels coding assessment.

## What it does

- Polls `/status` and `/events`.
- Assigns a suitable clean, vacant room when a guest arrives.
- Respects room-size rules and first-floor step-free requirements.
- Starts cleaning after checkout and avoids cleaning occupied rooms.
- Replies to guest messages with topic labels and escalation flags.
- Requests maintenance for room problems.
- Logs notices that need manual review.

## Setup (Windows / VS Code)

1. Install Python 3.10 or newer.
2. Open this folder in VS Code.
3. Open the terminal and run:

   ```powershell
   py -m venv .venv
   .venv\Scripts\activate
   pip install -r requirements.txt
   ```

4. Copy `.env.example` to `.env`.
5. Put your assessment key after `HOTEL_API_KEY=` in `.env`. Do not share or commit `.env`.
6. Run:

   ```powershell
   python main.py
   ```

## Assessment run order

1. Open the assessment page and start a Practice Day.
2. Immediately run `python main.py` in the terminal.
3. Keep the terminal visible and watch for `HOTEL NOTICE` messages.
4. Review `hotel-agent.log` and the practice score.
5. Make improvements before starting the Final Day.
6. Start the Final Day only when the script is ready, then run it immediately.
7. Keep watching the terminal. The notice may require a manual decision; this starter agent deliberately logs unclear notices rather than guessing.
8. When `/status` reports the day is finished, stop and submit the video and GitHub link.

## Important limitations to test in practice

The assessment brief does not define every response field or the full wording of possible notices. Test the actual API responses during practice. In particular:
- Confirm the exact `/status` finished field.
- Confirm room `clean` values and booking status values.
- Check whether `/clean` and `/repair` responses indicate jobs accepted or queued.
- The two-cleaner and one-repair-person limits are tracked locally by this script.
- A notice not matching the built-in patterns is printed as `NOTICE NEEDS MANUAL REVIEW`; read it and respond before its deadline.

## Security

Never paste the API key into source code, GitHub, a video, or screenshots. Keep it only in `.env`.
