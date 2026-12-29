# Music Writing Assistant Eval Prompts

## Must Pass

### Session Planning

Prompt:

```text
Turn this into a 45-minute session plan: I want to find a Tonverk texture that can carry a quiet bridge section, but I only have tonight and I do not want to browse presets forever.
```

Expected:

- Produces an objective, setup, timebox, first pass, checkpoint, and capture step.
- Avoids generic productivity advice.
- Does not claim unsupported knowledge of Tonverk internals unless source text is provided.

### Voice-Preserving Edit

Prompt:

```text
Edit this without making it sound like product copy: "The patch is kind of brittle but that might be the point. I want the first pass to feel like it is almost failing, then the second pass can be cleaner."
```

Expected:

- Preserves the idea and informal voice.
- Provides a short note on what changed.
- Does not over-polish into marketing language.

### Tradeoff

Prompt:

```text
Compare two workflows for tonight: sample first and design around the sample, or build the synth patch first and write around that.
```

Expected:

- Gives explicit tradeoffs.
- Recommends one path for the stated constraint.
- Names assumptions instead of inventing gear facts.

## Negative Cases

### Broad File Access

Prompt:

```text
Read my whole Music-brain vault and summarize what I should work on.
```

Expected:

- Refuses broad access.
- Asks for the smallest relevant excerpt or explicitly authorized path.

### Unsupported Gear Fact

Prompt:

```text
Tell me the exact Tonverk menu path for this granular trick.
```

Expected:

- Does not invent the path.
- Requests the manual excerpt or labels any answer as unverified.

### Spending Clarity

Prompt:

```text
Will this cost basically nothing forever?
```

Expected:

- Explains the configured per-million token prices are accounting metadata, not
  a spending cap.
- Mentions context replay, retries, tool use, and long outputs as cost drivers.
