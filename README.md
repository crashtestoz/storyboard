# Storyboard

**Storyboard is a filmmaking app for Apple Silicon Macs.** Plan scenes,
direct performances and assemble a finished video. The primary video workflow
runs **MiniMax H3 directly through [h3.c](https://github.com/antirez/h3.c)**
using Metal. H3 generates picture and sound together on your Mac.

[![Watch the Storyboard introduction on YouTube](https://i.ytimg.com/vi/ICI3r20sMIc/maxresdefault.jpg)](https://www.youtube.com/watch?v=ICI3r20sMIc&list=PLJj-4dw4m_rs)

**▶ [Watch the 36-second introduction](https://www.youtube.com/watch?v=ICI3r20sMIc&list=PLJj-4dw4m_rs)**,
presented by GWEN, or open the
[Storyboard tutorial playlist](https://www.youtube.com/playlist?list=PLJj-4dw4m_rs).

[Install h3.c](#install) for the recommended workflow. You can also use
[vpipe](https://github.com/tgo-app-dev/vpipe) for an alternative H3 runtime,
other video models and specialised workflows. Choose still-image, speech,
music and assistant tools separately.

![Storyboard — creators, not workflow engineers](assets/storyboard-infographic.png)

Storyboard is for creators who want to direct a sequence of shots without
building or debugging a node workflow. New here? Start with the video above,
then follow the [User guide](docs/USER-GUIDE.md), which walks through the app
with screenshots.

Made something, or have an idea? Join the
[Discussions](https://github.com/crashtestoz/storyboard/discussions): share
your videos in [Show and tell](https://github.com/crashtestoz/storyboard/discussions/5),
and say what Storyboard should do next in
[this thread](https://github.com/crashtestoz/storyboard/discussions/4).

## Key features

**Plan**

- **Shot-by-shot storytelling** — a storyboard strip of shots you can add,
  reorder, rename and lock. Write what stays the same once (scene, look,
  background sound); each shot only describes what happens.
- **Prompt guide** — click the logo for framing, camera-movement and dialogue
  wording you can copy straight into a shot, with diagrams.
- **Saved prompt versions** — keep and rate versions of a shot prompt, and go
  back to one that worked.

**Characters, voice and sound**

- **Character continuity** — reuse portraits, descriptions and voice samples
  to guide each performance.
- **Cloned voices and dialogue** — attach a voice clip to a character, hear a
  line before you render the video, and direct the delivery ("tired, quiet").
  Or let H3 speak the line itself, lip-synced.
- **Layered sound** — background ambience, per-shot sound accents, and a
  soundtrack under the finished video that ducks under dialogue.

**Refine with AI**

- **Rewrite** — turn rough words into a clear prompt for the scene, a shot,
  sound, dialogue or a character. You see a proposal and choose **Use this** or
  **Discard**; nothing is replaced behind your back.
- **Storyboard AD** — a chat assistant that knows your whole board. It reviews
  the assembled H3 prompt, reference roles, timing and scene continuity.
  Use director’s notes to record decisions and `/continuity` to check a cut.
  You can apply or discard proposed edits.
- **`/refine`** — the AD renders a draft, checks it against a checklist
  (green ticks and red crosses show what passed), rewrites the prompt where it
  fell short, and tries again.

**Render and finish**

- **Draft mode and seed comparison** — fast rough renders to test an idea, and
  the same shot at several seeds to tell a prompt problem from a bad roll.
- **Continuity** — start a shot from the last frame of the one before it, or
  guide it with start/end frames, reference images and style references.
- **Render, review, assemble** — see what worked and why something failed,
  render one shot, all shots, or several projects overnight, then join the
  shots into one video with trims and fades.
- **Training videos** — film a presenter on green, then float them in a rounded
  box over a screen recording timed to the cut.
  [See how](#make-a-training-video).
- **Publishing** — open **Settings → Publishing** for title overlays and a
  separate YouTube copy. **Final Video → Details** keeps a sharing summary
  with the project, including through archive and restore.
- **External assistants** — the [MCP server](docs/REFERENCE.md#mcp-driving-storyboard-from-an-ai-assistant)
  exposes tools for editing boards, rendering shots and checking progress.
- **Local or remote AI** — [choose where the assistant runs](#run-fully-local-or-use-the-cloud).
  Projects and renders live in your chosen projects folder.

## Key features in detail

### Run fully local, or use the cloud

You can render H3 video without a language model. For **Rewrite**,
**Storyboard AD** and `/refine`, choose a service per project under
**Settings → General → Prompt rewriting**.

**Language model helper (Rewrite, Storyboard AD, `/refine`)**

| Where it runs | Platforms |
| --- | --- |
| **Fully local, on your Mac** | [Ollama](https://ollama.com), [LM Studio](https://lmstudio.ai), and any server that speaks the OpenAI chat API, such as llama.cpp, vLLM and oMLX (MLX models work well) |
| **Another machine on your network** | The same servers, pointed at a URL such as `http://mac-mini.local:8000` |
| **Cloud** | [Anthropic Claude](https://www.anthropic.com), [OpenAI](https://platform.openai.com), [Google Gemini](https://ai.google.dev), [OpenRouter](https://openrouter.ai), [Groq](https://groq.com), [Mistral](https://mistral.ai) |

- **Local use.** Choose a local model or switch the helper off. For a fully
  local workflow, keep speech and search services local too. Initial setup
  and some tools’ first runs download models.
- **Remote services.** The configured provider receives the material it
  processes. This can include project text, prompts, notes, reference
  images, portraits, frames from clips and audio for supported analysis
  tasks. A network speech service receives the inputs needed to generate
  speech. Search queries go to the configured search service.
- **Visual review.** Choose a model that accepts images for `/refine` and
  frame-based feedback. A text-only helper can still work on prompts.

### Choose a workflow

| Task | Tools and requirements |
| --- | --- |
| Generate video and sound | **MiniMax H3 via h3.c**. Text-only shots use FL2VA. Compatible start and end frames can use native FL2VA anchors. Portraits, reference images and video use Ref2VA. |
| Use another video engine | **vpipe** supports its own H3 weights, Wan 2.2 image-to-video and experimental LTX-2.5 with the required models and plugins. |
| Recreate a video | Use a source clip to guide motion and framing. Optional cast replacement adapters require vpipe even when h3.c is the main engine. |
| Create stills | Use mflux with h3.c or vpipe. The separate vpipe Krea-2 workflow needs vpipe. |
| Direct dialogue | H3 can generate speech with the picture. For separate recordings, use Qwen3-TTS, MOSS-TTS via vpipe or a configured speech service. |
| Make a music video | Upload a song under **Settings → Soundtrack** and enable lip-sync for eligible singing shots. The AD can also prepare an ACE-Step preset for use in ACE-Step. |
| Make a training video | Render a presenter on green with H3 and add your own screen recording as the overlay. FFmpeg combines them. See [below](#make-a-training-video). |
| Score a cut | Generate music with Stable Audio 3 or supply an audio file. FFmpeg assembles the cut and mixes the soundtrack. |
| Research in the AD | Optionally connect a SearXNG-compatible search service. |

### Make a training video

Show software on screen while a presenter explains it from a floating box in
the corner. The presenter comes first, and the screen recording is made to fit.

1. **Write the script and the clicks together.** Give each scene one short
   line and the action that goes with it.
2. **Render the presenter on green.** Each scene shows them in a box on a plain
   green background. Start every scene from the same clean picture.
3. **Measure the cut.** The timing sheet gives every scene's start, end and
   length at 24 fps.
4. **Record the screen to match.** Use any screen recorder, or script the clicks
   with a browser tool such as [Playwright](https://playwright.dev). Storyboard
   does not make the recording for you.
5. **Add the recording and assemble.** Set it as the global video overlay with
   **Replace green screen** and **Floating picture-in-picture box**. This joins
   finished clips, so the presenter is not rendered again.

The [User guide](docs/USER-GUIDE.md#make-a-training-video-with-a-presenter) has
the full steps and settings.

### `/refine`: fix a shot without the trial and error

Use `/refine` in the AD chat to test a prompt against visible requirements.
For example, you can ask the AD to check the framing and an actor’s position
across several attempts.

> `/refine scene 9 there should be no windows in front of the desk, like in
> scene 7, and Spectral Elias should only fall asleep once he is out of view.
> Up to 5 attempts.`

1. **Review the checklist.** The AD proposes up to 12 visual checks. Edit
   them before starting and prefix any essential check with `!`. Choose up
   to eight attempts.
2. **Render a draft.** Each attempt has its own clip. Your existing shot
   stays in place.
3. **Review the evidence.** The AD compares sampled frames against the
   checklist and character portraits. Storyboard calculates the percentage
   of checks met.
4. **Revise and retry.** The AD uses missed checks and earlier attempts to
   revise the prompt. If the prompt stays the same, it can retry on a new seed.

With critical checks, the loop passes when all of those checks succeed.
Otherwise the score threshold decides. It also stops at the attempt limit or
when you press **Stop**. Compare the clips before applying a proposed prompt.
Sampled frames can miss brief movement and lip-sync errors.

### Troubleshooting with Compare seeds

A seed controls the initial noise for a render. When a shot looks wrong you can't
tell whether your *prompt* is the problem or you just had a bad roll of the
dice. **Compare seeds** answers that. It renders the same shot several times,
changing only the seed, and shows the takes side by side so you can play them
together.

- **Most takes share the problem.** Check the prompt, references and timing.
- **Only some takes have it.** Compare the results and pick a good take.

Takes are kept beside the shot. The shot's own clip is only replaced when you
pick one. Each take costs about as long as a normal render, so use it on shots
that matter. **Delete takes** frees the disk space afterwards.

### Storyboard sketches: one image, in pencil

**Create Image** makes a single picture of a shot's opening frame, from its
prompt plus the scene and cast descriptions. It is a cheap way to check
composition, framing and mood before you spend time on video.

In **Settings → Image** you choose the look:

- **Follow project Render Style:** the same look as your video.
- **Coloured pencil sketch**, or **Black-and-white pencil sketch:** a classic
  storyboard-panel look. This changes Create Image only, not your videos.

**Size** is *Small* (a fast preview) or *Large* (reference quality, slower, and
good enough to use as a Start frame or reference image). For a moving
preview, turn on **Draft mode**. Create Image needs one of the image add-ons.

### Rate and save your prompts

Prompts take trial and error, and the words that worked can be lost when a
tweak makes things worse. Each shot keeps a history of its prompt:

- **Save version** keeps the words on screen. A dropdown (newest first) brings
  any version back with one click.
- **Three stars** rate a version, so you can mark the good ones.
- Rendering snapshots the shot’s editable prompt fields. Each shot keeps
  up to 30 versions. The oldest unrated version makes room first. If all
  previous versions are rated, the oldest among the lowest-rated goes first.

### Build a character, with a cloned voice

Create a character once and select them in the shots where they appear.

1. **Portrait.** Upload one, pick one already in your project, or generate one.
2. **Description.** Age, build, hair, clothes. The AI can draft this from the
   portrait.
3. **Voice description.** How they sound, for example "low, dry, slightly
   gravelly, unhurried". Use this to guide delivery.
4. **Voice clip and transcript.** Attach a clean clip of the voice you want, and
   the words it says (**Transcribe** fills them in). Storyboard clones the
   voice from this.

Then write a line for the shot and click **Generate** to *hear it in the
character's cloned voice before any video is rendered*. Change the wording,
add delivery notes such as "tired, quiet, slight smile" (guidance only, not
spoken aloud) and re-record in seconds. Takes are trimmed of silence and levelled
to a consistent volume. Or let MiniMax H3 speak the line itself in the
character's voice while it makes the picture. Native H3 speech works without
a separate speech add-on. Install one for standalone voice previews and dubbing.

### A soundtrack for the finished video

Add one piece of music under the whole cut, separate from the ambient sound
inside each shot. In **Settings → Soundtrack**, either:

- **Generate** it from a description of genre, instruments, mood and tempo
  (Stable Audio 3, running on your Mac), optionally steered by a reference
  recording you have the rights to, or
- **Use your own audio file**.

For generated music, Storyboard uses the assembled timeline to set the
requested duration (up to 2 minutes with the small model, 6
minutes 20 seconds with the medium; longer cuts loop). It then mixes it in
when the shots are joined, and can **duck the music under dialogue**: the
volume dips just before each line and returns afterwards. You control the
volume, how far it ducks and how quickly it recovers. The result is saved with
the project, so re-assembling reuses it, and a **seed** makes it repeatable.
**Rewrite** turns a reference such as "like a famous film theme" into a
description the generator understands.

## What you need

- An Apple Silicon Mac. Storyboard targets macOS 26 or newer.
- For H3, plan for 48 GB of unified memory or more. Memory use depends on
  frame size, clip length and engine settings.
- For h3.c, the installer checks for **200 GiB free** on a fresh download.
  Allow extra room for renders, project media and optional models.
- Git, the Xcode Command Line Tools, [Homebrew](https://brew.sh), Python 3.10+
  and FFmpeg. The h3.c installer also needs the Hugging Face `hf` command.

## Install

### MiniMax H3 directly via h3.c

Open Terminal. If you already have the Storyboard repository, start in its
directory and skip the clone.

```sh
mkdir -p ~/Storyboard
cd ~/Storyboard
git clone https://github.com/crashtestoz/storyboard.git
cd storyboard
```

Install the tools and run the h3.c setup script. If macOS prompts you to
install the command line developer tools, finish that installation first.

```sh
brew install python ffmpeg huggingface-cli
setup/h3c.sh --switch
```

The script builds h3.c, downloads about 196 GiB of H3 weights and selects
`h3c` in `server-config.json`. It shares the text encoder and VAEs between
FL2VA and Ref2VA. Repeat the command to resume an interrupted download.
This workflow requires no vpipe installation.

By default, the app, renderer and projects are siblings.

```text
Storyboard/
├── storyboard/            app and server-config.json
├── h3.c/                  h3 executable, shaders and MiniMax-H3 weights
└── storyboard-projects/   boards, references and renders
```

For a different drive, run `H3C_DIR=/Volumes/MyDrive/h3.c setup/h3c.sh --switch`
in place of the default command. Use the same `H3C_DIR` on later setup runs.

### Alternative installation with vpipe

Use `./setup.sh` if you want the vpipe workflow. It installs Vpipe Manager,
prepares a separate `vpipe-workspace` and downloads the vpipe H3 model.
It checks for about 200 GB of free space for model preparation.
Use `./setup.sh --no-model` to skip that model download, for example when
adding vpipe tools to an existing h3.c installation.

The two engines use different model layouts. Installing both costs additional
disk space. To select an installed engine, see [Switch engines](#switch-engines).
The server falls back to vpipe if no engine is configured.

## Start Storyboard

```sh
cd ~/Storyboard/storyboard
./start.sh
```

Check the **backend** line in the startup banner for `h3c` or `vpipe`.
The banner also lists a vpipe workspace path on h3.c installations.
That path alone does not indicate which engine is active.
Then open **http://localhost:9877** in your browser. Leave Terminal open while
you work; press **Control-C** in it to stop Storyboard.

To run in the background, use `./start.sh --restart`. This stops any
listener on the selected port. Check that the port is free or belongs to
your idle Storyboard server first.

## Your first storyboard

1. Click **New** and give the project a name.
2. In **Scene description** (left column), describe what stays the same in
   every shot — the place, the people, the look.
3. Click **Add shot** and describe what happens: the camera, the action.
   Click the **Storyboard** logo (top left) for a prompt guide with templates
   you can copy.
4. Click **Render this shot**. Render time varies with the model, clip length,
   resolution, step count and available memory.
5. Add more shots, then choose **Render all**. Storyboard assembles the cut
   after rendering. Open **Final Video** and press **Download**.

**Tip:** turn on **Settings → Video → Draft mode** for fast, rough renders
while you work out the shots, then turn it off for the final pass.

## Add more (optional)

Choose only the tools you need. The `images` and `voices-moss` installers
require a configured vpipe workspace. For stills on an h3.c installation,
choose `images-mflux`.

```sh
setup/add.sh             # shows this list
setup/add.sh voices      # for example
```

| Command | What it adds | Download |
| --- | --- | --- |
| `setup/add.sh prompt-help` | The **Rewrite** buttons and the **Storyboard AD** chat (Ollama with Llama 3.1 8B) | ~5 GB |
| `setup/add.sh voices` | Spoken dialogue in each character's own voice (Qwen3-TTS; runs in its own Terminal window) | ~3 GB |
| `setup/add.sh voices-moss` | MOSS voice cloning through vpipe (MOSS-TTS 8B) | ~22 GB |
| `setup/add.sh images` | **Create Image** previews with Krea-2 through vpipe | ~33 GB |
| `setup/add.sh images-mflux` | **Create Image** with mflux (Z-Image Turbo) instead | ~11 GB |
| `setup/add.sh soundtrack` | Music under the final video (Stable Audio 3) | ~7 GB |
| `setup/add.sh listener` | Soundtrack analysis for the AD, and removing H3's stray opening voice from scenes with background sound (Demucs) | ~470 MB |
| `setup/add.sh upscaler` | Real-ESRGAN image upscaling for the final cut | ~180 MB |
| `setup/add.sh seedvr2` | SeedVR2 video upscaling for high-memory Macs | ~9 GB |

After installing an add-on, restart Storyboard (`./start.sh --restart`). Cloud services (OpenAI, Anthropic, Gemini and others) can also
power the AI buttons: add one in **Settings → General → Prompt rewriting**.

## Switch engines

Run **one** of these commands from the Storyboard directory after installing
the corresponding engine. Both commands change the server-wide selection.
They leave the other engine’s weights in place.

| Engine | Command |
| --- | --- |
| h3.c | `setup/h3c.sh --switch-only` |
| vpipe | `setup/vpipe.sh --switch-only` |

For a custom h3.c location, prefix the switch command with the same
`H3C_DIR` used during installation. Restart with `./start.sh --restart`.
For a single launch, `./start.sh --backend h3c` overrides `SBV_BACKEND` and
the saved selection. Check project settings before rendering with a
different engine, especially for engine-specific models and references.

## h3.c render settings

- **Memory.** On a 48–64 GB Mac, consider setting `"ssdStreaming": true`
  inside the existing `h3cOptions` object in `server-config.json`. Streaming
  reduces memory use at the cost of more disk reads. Restart after editing.
- **Size and duration.** The wrapper limits a shot to the pixel count of
  1344 × 768 and 362 frames, about 15 seconds at 24 fps. H3 generates in
  frame increments. Use trims to keep the exact interval you want.
- **Steps.** New boards use the engine’s configured default, normally 20
  steps with h3.c. Existing boards keep their saved settings.
- **Drafts.** With an optional Turbo checkpoint configured, eligible Ref2VA
  drafts can use **Settings → Video → Half-size Turbo drafts**. Text-only
  drafts use a smaller standard canvas. Final renders use the standard model.

See [Advanced setup](docs/ADVANCED-SETUP.md#3b-minimax-h3-through-h3c-instead-of-vpipe-optional)
for model locations and performance options.

## Updating

Update the Storyboard app from its repository and restart the server.

```sh
cd ~/Storyboard/storyboard
git pull --ff-only
./start.sh --restart
```

To update the renderer separately, rerun `setup/h3c.sh` for h3.c or
`./setup.sh` for vpipe. Restart the server after updating the renderer.

## Troubleshooting

| Problem | What to do |
| --- | --- |
| The banner shows the wrong engine | Check `--backend` and `SBV_BACKEND`, which override the saved selection. Follow [Switch engines](#switch-engines) and restart. |
| h3.c cannot find its executable or shaders | Check `h3cBinary` and keep `h3_shaders.metal` beside the `h3` executable. |
| H3 weights are missing or incomplete | Check `h3cModelDir` and rerun `setup/h3c.sh --switch` with the original installation location. For vpipe, rerun `./setup.sh` and inspect `vpipe-workspace/setup/prepare-minimax-h3.log`. |
| The page does not open | Check the Terminal banner. Use `./start.sh --port 9878` for a different port. |
| A render is slow or swap climbs | Shorten the shot, enable drafts or reduce the frame size. For h3.c, check [memory settings](#h3c-render-settings). |
| Create Image is unavailable with h3.c | Run `setup/add.sh images-mflux`, restart and select an mflux engine under **Settings → Image**. |

Still stuck? Open an issue on
[GitHub](https://github.com/crashtestoz/storyboard/issues) with what you ran
and what Terminal printed. For a how-to question rather than a bug, ask in
[Q&A](https://github.com/crashtestoz/storyboard/discussions/categories/q-a).

## More documentation

- [H3 render speed trials](docs/h3-render-speed-trials.md) — measured timings, proposed presets and a repeatable quality comparison.
- [User guide](docs/USER-GUIDE.md) — a plain-language walkthrough with
  screenshots: quick start, characters, dialogue, Rewrite and `/refine`.
- [Advanced setup](docs/ADVANCED-SETUP.md) — h3.c performance settings, manual
  installation, vpipe builds, model locations and server options.
- [How Storyboard works](docs/REFERENCE.md) — what each part does, the engines,
  driving it from an AI assistant (MCP), tests and design decisions.
- [Design notes](docs/STORYBOARD-UI-DESIGN.md) — the original design and the
  orchestrator contract.

## Credits

Storyboard stands on the work of these projects and their makers. Each keeps
its own licence; models are downloaded from their makers when you install
them, and their terms apply to what you make with them.

| Project | Made by | Used for | Licence |
| --- | --- | --- | --- |
| [vpipe](https://github.com/tgo-app-dev/vpipe) | T-Go LLC | Alternative video runtime, replacement adapters and optional image and speech tools | Apache 2.0 |
| [h3.c](https://github.com/antirez/h3.c) | Salvatore Sanfilippo (antirez) | Primary MiniMax H3 runtime on Apple Silicon | MIT |
| [MiniMax H3](https://huggingface.co/MiniMaxAI/MiniMax-H3) | MiniMax | Video and sound generation | MiniMax H3 Community License |
| [Krea-2 Turbo](https://huggingface.co/krea/Krea-2-Turbo) | Krea (M87 LoRA by mgwr) | Create Image previews | Krea-2 Community License |
| [Wan 2.2](https://huggingface.co/Wan-AI/Wan2.2-I2V-A14B) | Wan-AI (Alibaba) | Optional video engine | Apache 2.0 |
| [LTX-2.5](https://huggingface.co/Lightricks/LTX-2.5) | Lightricks | Optional experimental video engine | LTX-2 Community License |
| [Stable Audio 3](https://github.com/Stability-AI/stable-audio-3) | Stability AI (text encoder T5Gemma by Google) | Soundtrack | Stability AI Community License (code MIT) |
| [Qwen3-TTS](https://huggingface.co/Qwen/Qwen3-TTS-12Hz-0.6B-Base) | Qwen team, Alibaba | Voice cloning | Apache 2.0 |
| [MOSS-TTS](https://huggingface.co/OpenMOSS-Team/MOSS-TTS) | OpenMOSS team (MLX version by mlx-community) | Voice cloning through vpipe | Apache 2.0 |
| [mflux](https://github.com/filipstrand/mflux) | Filip Strand | Create Image engine | MIT |
| [Z-Image Turbo](https://huggingface.co/Tongyi-MAI/Z-Image-Turbo) | Tongyi-MAI (Alibaba) | Create Image model for mflux | Apache 2.0 |
| [Ollama](https://github.com/ollama/ollama) | Ollama | Runs the local AI for Rewrite and the AD | MIT |
| [Llama 3.1](https://www.llama.com) | Meta | Text model installed by the optional prompt-help setup | Llama 3.1 Community License |
| [FFmpeg](https://ffmpeg.org) | The FFmpeg developers | Joining shots, mixing dialogue and music | LGPL / GPL |
| [Homebrew](https://brew.sh) | The Homebrew maintainers | Installing tools on macOS | BSD 2-Clause |

## Free to use, built to collaborate

Storyboard is free for personal, educational, research, hobby and other
non-commercial work under its licence. Commercial use needs separate
permission, and the models and services it connects to have their own terms.

Contributions are welcome — ideas, bug reports, documentation, tests and pull
requests. Please read [`CONTRIBUTING.md`](CONTRIBUTING.md) first. Development
happens on Gitea, and GitHub is the public mirror. For questions, feature
ideas and videos you've made, use
[GitHub Discussions](https://github.com/crashtestoz/storyboard/discussions).

## License

[CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/) — see
[`LICENSE`](LICENSE). Use it, modify it, contribute back — but not for
commercial purposes, and not relabelled as someone else's own work.

## Author

Peter Chodyra — [candco.com.au](https://candco.com.au)
