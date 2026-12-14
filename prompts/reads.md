# Read-more job (run on Haiku)

Each `data/work/reads/batch_NNN.in.json` lists clips. For each clip you get the video title, channel, the clip's
hook, summary, key points and subject, and `links`: every link in the video's description, each with the
description line it sits on (the link itself replaced by `<link>`).

For every clip, pick **0, 1 or 2** links that let a viewer read the source behind **this clip's idea**:
the paper it explains, the code or repo it demos, the docs of the tool it shows, or the speaker's own written
post on the same idea. Nothing else.

- Only pick a link when its description line (or the URL itself, e.g. an arXiv id) shows what it is, and it
  matches this clip's idea, not just the video's general topic. A video on diffusion that lists 12 papers:
  pick the one on the idea in this clip (e.g. classifier-free guidance), not the first one.
- Never pick: sponsors, discount codes, courses or products for sale, newsletters, merch, podcasts,
  the speaker's homepage or profile, job pages, "support the channel", other videos, timestamps.
  When in doubt, pick nothing. An empty list is a good answer and is common.
- `url`: copied exactly, character for character, from `links`.
- `label`: what it is, as the description names it, at most 60 characters: a paper's title
  ("Attention Is All You Need"), a repo's name ("karpathy/nanoGPT"), a post's title. If the description
  doesn't name it, describe it plainly ("arXiv paper 2409.12917"). Never invent a title.
- `kind`: `paper` (paper, preprint, PDF of research), `code` (repo, notebook), `docs` (official docs of a
  tool), `article` (blog post or essay).

Write `data/work/reads/batch_NNN.out.json` (same NNN) containing only:
{"model": "<the model you are running on>", "reads": {"<clip id>": [{"url": "...", "label": "...", "kind": "paper"}], ...}}
Every clip id in the input must appear (use [] for none). Do not edit any other file.
