# Forward Deployed Engineer: take-home assignment

**Time:** you have 48 hours from when you receive this. We expect about 6 hours of work; spend them whenever suits you, and tell us roughly how long you spent.

## The scenario

Rohan used the "Customize Trip" builder on thomascook.in to plan a Paris + Switzerland trip from Mumbai, and left his number to see the price. Two minutes later, Ria, a voice AI agent, calls him.

A great call feels like talking to a friend who knows Europe well. She takes the time to understand who's going and why. She helps them picture the trip and shapes it with them. She recommends what genuinely fits, even when it's cheaper. And she gets them to book, honestly.

The starting point, [`starter_prompt.md`](starter_prompt.md), is nowhere near that. This is a practice scenario built on public data from thomascook.in. Thomas Cook is not involved.

## What to build

**1. A system that makes the agent great.** Build something that takes Ria from the starter prompt to a genuinely great salesperson, and that can show it got better. How it works is up to you: how calls get tested, how a call is judged, and what gets changed between versions. Our only requirements:
- it runs on real speech-to-speech audio calls;
- it starts from `starter_prompt.md`;
- you keep a record of every version and what improved it.

Your own judgment counts too: listen to calls, and tell us what you heard and what you did about it.

**2. Then make it cheap.** Bring Ria's cost per minute of call as low as you can without losing the quality you reached. Measure cost from the API's own usage reports at Google's published paid prices.

**3. Ship it like it's going to production.** People will call this agent, and not all of them will be friendly. Build it so that's safe.

## Rules
- Use the Gemini API for the agent: any models, in any combination. A free key from [Google AI Studio](https://aistudio.google.com) needs no card, and its free tier includes the Live models.
- Any AI coding tools are fine, free tiers included. You shouldn't need to spend any money. If a limit blocks you, tell us.
- No phone line is needed.
- Your agent must follow [`INTERFACE.md`](INTERFACE.md) exactly. We test every submission with our own automated callers through it. Everything else about how you build it is your call.

## The data
`data/` has what we crawled from thomascook.in:
- Rohan's lead and the trip he built;
- all Paris + Switzerland packages, with full details;
- a price guide;
- flight fares;
- company facts and offers;
- screenshots of the website journey.

Treat these prices as today's live prices. Use as much or as little as you like, and add your own knowledge where it helps.

## What to send
A repo or zip containing:
- a **README** that tells us how to:
  - start your final agent;
  - start your baseline (the starter prompt, unchanged);
  - run your improvement system from the starter prompt ourselves, for a few rounds.
- **The record of versions**: what changed each time, whether your system or you made the change, and how quality and cost moved.
- **NOTES.md**, one or two pages:
  - how it works and why you built it that way;
  - what you heard in the calls;
  - what didn't work;
  - where the cost goes;
  - what you'd do with another week.
- **A few recorded calls** of your final agent.
- **Your full AI chat exports** from building this, unedited.

## How we judge
We call your final agent with our own callers, run your improvement system ourselves, check your cost from your logs, and read your notes and chats. The strongest submissions get a call: we talk to your agent, and ask you to change something live.

We care most about how you think. Open-ended is on purpose.
