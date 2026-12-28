# Storyboard User Guide

Storyboard turns a written idea into a finished video, one shot at a time. You describe a place, add characters, write what happens in each shot, and Storyboard makes the clips and joins them together. Everything runs on your own Mac.

This guide is for creators, not engineers. You don't need to know how the video is made. You only need to know where to click and what to write.

**Contents**

1. [Quick start: your first video](#1-quick-start-your-first-video)
2. [A tour of the screen](#2-a-tour-of-the-screen)
3. [Set the scene (things that stay the same)](#3-set-the-scene-things-that-stay-the-same)
4. [Writing a shot](#4-writing-a-shot)
5. [Characters](#5-characters)
6. [Dialogue and voices](#6-dialogue-and-voices)
7. [Sound and music](#7-sound-and-music)
8. [Camera and framing](#8-camera-and-framing)
9. [Rewrite: let the AI polish your words](#9-rewrite-let-the-ai-polish-your-words)
10. [Fine-tuning with the Storyboard AD and /refine](#10-fine-tuning-with-the-storyboard-ad-and-refine)
11. [Pictures to guide a shot](#11-pictures-to-guide-a-shot)
12. [Shot controls: length, quality and seeds](#12-shot-controls-length-quality-and-seeds)
13. [Rendering, reviewing and finishing](#13-rendering-reviewing-and-finishing)
14. [Settings](#14-settings)
15. [Troubleshooting](#15-troubleshooting)
16. [Glossary](#16-glossary)

> **Before you start.** Installing Storyboard is covered in the [README](../README.md). A few features need an optional add-on: **Rewrite** and the **Storyboard AD** need a language model, **voices** need a speech add-on, and **Create Image** needs an image add-on. If a button is greyed out, hover over it. The tooltip tells you what is missing.

The screenshots in this guide use the *Echos in Time* project, so you'll see its characters and shots.

---

## 1. Quick start: your first video

This takes about ten minutes of your time. The Mac then does the slow part.

### Step 1. Start Storyboard and make a project

Open **http://localhost:9877** in your browser. Click **New** in the top bar, type a name and press OK. You now have an empty project.

![An empty project, with Add shot at the top left](images/user-guide/quick-add-shot.png)

### Step 2. Describe the scene

On the left, fill in the three boxes that stay the same in every shot:

![The three scene boxes: Scene description, Render style, Background sound](images/user-guide/quick-scene.png)

1. **Scene description.** The place and the look. *Example: "A small seaside café on a quiet morning. Whitewashed walls, blue shutters, a stone terrace overlooking a calm harbour."*
2. **Render style.** How it should look on camera. *Example: "Photorealistic cinematic live action, soft natural light."*
3. **Background sound effects.** The ambient sound under every clip. *Example: "Gentle waves, distant gulls, cups clinking."*

Click any of the three boxes to open a larger editing window. Your changes are saved as you type, and the **Rewrite** button is in that window.

### Step 3. Add a shot

Click **Add shot**. A new card appears in the storyboard strip along the top, and the shot editor opens in the middle.

### Step 4. Write what happens

Give the shot a name, then fill in the four prompts in the **Shot prompt** box: camera, clothing, setting and action.

![The shot editor with a name and a prompt](images/user-guide/quick-shot.png)

1. **Shot name.** For you only, so use anything memorable.
2. **Shot prompt.** The template gives you four headings. Fill each in with a sentence or two.
3. **Render this shot.** Starts the video.

> **Tip.** Click the **Storyboard** logo (top left) at any time for the Prompt guide, with copy-and-paste camera moves and wording. See [section 8](#8-camera-and-framing).

### Step 5. Try a quick draft

Before the real render, open **⚙ Settings → Video** and switch on **Render drafts**. Drafts are fast and rough, so you can check the idea cheaply. Switch drafts off for the final render.

### Step 6. Render and watch

Click **Render this shot**. The card in the strip shows progress. The first render takes longest because the model has to load. When the card says **Done**, the clip plays on the right under **Scene Clip**.

![The output panel with the finished clip and its progress steps](images/user-guide/output-scene-clip.png)

### Step 7. Add more shots, then finish

Repeat steps 3 and 4 for each new shot, then click **▶ Render all**. When every shot is done, open the **Final Video** tab and click **Download**.

Open **Final Video → Details → Video summary for sharing** to copy the render statistics. Storyboard saves this text in `storyboard.json` each time it successfully assembles a cut. It follows the project through archive and restore. A partial cut counts only the clips it contains. Moving the MP4 alone leaves the summary in the project.

![The Final Video tab with Re-Assemble and Download](images/user-guide/output-final-video.png)

That's the whole loop. The rest of this guide is about making each step better.

---

## 2. A tour of the screen

![The Storyboard screen, numbered](images/user-guide/overview.png)

| # | What it is | What you do there |
| --- | --- | --- |
| 1 | **Storyboard strip** | Your shots in order. Click one to edit it. Drag to reorder: rendered clips move with their shots. A deleted shot's clip is kept in the project's `work/deleted-scenes/` folder. You can't move or delete shots while the project is rendering. |
| 2 | **Project settings column** | Scene description, render style, background sound, cast and style references. These apply to every shot. |
| 3 | **Shot editor** | Everything about the selected shot: its words, characters, pictures and controls. |
| 4 | **Output panel** | The picture, the clip and the finished video, plus how the render is going. |
| 5 | **Render all** | Renders every shot that needs it. |
| 6 | **⚙ Settings** | Video size, voices, music and other options. |

On the far right edge is the **Storyboard AD** tab, an assistant you can chat with ([section 10](#10-fine-tuning-with-the-storyboard-ad-and-refine)).

### The top bar

![The top bar](images/user-guide/top-bar.png)

| # | Button | What it does |
| --- | --- | --- |
| 1 | **New** | Starts a new project. |
| 2 | **Open** | Lists every project on your Mac, with how many shots are rendered. |
| 3 | **Export ▾** | Downloads the project as a ZIP. Choose **Export All** (everything, including the rendered clips and the final video) or **Export Setup (no video)** (your words, pictures, voices, prompts and logs, without the video). |
| 4 | **⚙ Settings** | Project and system options. |
| 5 | **▶ Render all** | Renders every shot that is new or has changed. |
| 6 | **Batch Render** | Renders several projects one after another, for example overnight. |
| 7 | **Re-Assemble** | Joins the finished clips into one video. |

### The shot strip

![The storyboard strip](images/user-guide/shot-strip.png)

Each card shows the shot number, a thumbnail, its name, size, length and status.

| Label | Meaning |
| --- | --- |
| **Draft** | Not rendered yet. |
| **Done** | Rendered and up to date. |
| **Changed** | Rendered, but you've edited something since. It needs another render to match. |
| **chained** or **from 3** | This shot starts from the last picture of the previous shot (or of shot 3), which keeps the action continuous. |
| **Locked** | Protected from edits and renders ([section 12](#12-shot-controls-length-quality-and-seeds)). |

Your work saves automatically. The word **saved** at the top confirms it.

---

## 3. Set the scene (things that stay the same)

Everything in the left column is reused for every shot, so you write it once.

| Box | Put here | Don't put here |
| --- | --- | --- |
| **Scene description** | The place, time of day and mood. | What happens in a specific shot. |
| **Render style** | The look: photoreal, animated, grainy film, colours, lenses. | People or places. |
| **Background sound effects** | Ambience heard in every clip: wind, traffic, hum. | Music (see [section 7](#7-sound-and-music)) or speech. |

The switch **Render into each shot** under the sound box controls whether that ambience is made inside each clip. Turn it off if you'd rather add sound at the end.

> **Tip.** Keep these boxes short and concrete. "Rain-soaked Tokyo alley at night, neon signs, wet asphalt" works better than "a moody atmospheric city".

---

## 4. Writing a shot

Click a card in the strip, then work down the tabs in the middle.

| Tab | What goes in it |
| --- | --- |
| **Shot prompt** | What the camera sees and what happens. |
| **Dialogue** | What a character says, and how. |
| **Sound accents** | Short sounds tied to this shot only. |
| **Prompt** | A read-only view of the full text Storyboard will send, with each part labelled by where it came from. |

A small blue dot on a tab means it has something in it. Only **Shot prompt** shows the cast, frames, trim, reference images and render settings below the tabs; the other tabs show just their own content.

### The four-part prompt

New shots start with this template. Fill in each line:

| Heading | Describe |
| --- | --- |
| **Camera Direction & Framing** | How the camera moves and how close it is. |
| **Clothing / Appearance** | What people wear and look like in this shot. |
| **Setting** | Where this shot happens. |
| **Pose / Action** | What the people do, in order. |

> **Good to know.** The prompt box is for the shot only: action, camera and mood. Don't repeat the scene description. Storyboard adds it for you.

### Save versions of your prompt

Above the prompt is a version bar. Click **Save version** before a big rewrite. The stars let you rate a version. If a new attempt turns out worse, you can go back to a version you liked.

### Check what will actually be sent

Open the **Prompt** tab to see the full text, split into labelled parts: scene, each character, your shot, the background sound and the shot's accents. If something odd happens in a render, this is the first place to look.

![The Prompt tab](images/user-guide/tab-resolved.png)

---

## 5. Characters

A character keeps the same face, clothes and voice in every shot. You create them once in the **Cast** box in the left column.

![The cast list](images/user-guide/cast-panel.png)

Each cast row shows a small portrait and tags like **img** (has a picture) and **voice** (has a voice clip).

### Add a character

Click **+ Add character**.

![The new character window](images/user-guide/cast-new.png)

### Fill in the character window

![Editing an existing character](images/user-guide/cast-edit.png)

| # | Field | What to do |
| --- | --- | --- |
| 1 | **Name** (required) | The name you'll use in your prompts. Keep it short and unique. |
| 2 | **Description** (required) | Age, build, hair, clothes: whatever must stay consistent. Click **Rewrite** to have the AI draft one from the portrait. |
| 3 | **Voice** | How they sound: "low, dry, slightly gravelly, unhurried". Added to every line they speak. |
| 4 | **Reference image** | A portrait. Upload one, pick one from your project, or click **Generate image**, which sits beside the field's label. Progress shows under the picture. |
| 5 | **Reference voice** | A short clip of the voice you want, for cloning. |
| 6 | **What the voice clip says** | The words spoken in that clip. Click **Transcribe** to fill it in automatically. |
| 7 | **Save** | Saves the character. |

Only the name and description are required. A portrait makes the biggest difference to how consistently someone looks. If you have a clean, front-facing picture, use it.

> **Tip.** A voice clip works best when it is clean: one voice, no music or background noise. Type exactly what is said into **What the voice clip says**, or let **Transcribe** do it.

### Put characters into a shot

Under the prompt, **Characters in this shot** lists everyone in your cast. Click a name to include them. Highlighted names are in the shot. Then **refer to them by name** in the shot prompt ("Mara sprints past Elias").

![Characters in this shot, with Elias and Spectral Mara selected](images/user-guide/cast-in-shot.png)

Only the characters you tick are sent to the video model. Leave out anyone who isn't on screen.

> **Same person, different look?** Make a second character, as the *Echos in Time* project does with "Mara" and "Spectral Mara". It's the easiest way to show one person in two states.

---

## 6. Dialogue and voices

Open the **Dialogue** tab to give a character a spoken line.

![The Dialogue tab](images/user-guide/tab-dialogue.png)

| Field | What it's for |
| --- | --- |
| **Dialogue source** | *Who* makes the voice. See the table below. |
| **Spoken words** | The exact line. Use **Rewrite** to adapt it to the speaker's style. |
| **Line starts at (sec into the clip)** | *When* the line begins, counted from the start of the clip. Leave it at 0 and Storyboard gives the line a short lead-in by itself. |
| **Voice direction** | *How* it's said: "tired, quiet, slight smile". This is guidance only and isn't spoken aloud. |

If a shot has more than one character, pick who is speaking from the list.

H3 rounds custom lengths up to a supported frame count. The prompt preview and dialogue cues use that generated duration. Check the resolved prompt for warnings when a cue falls outside the clip, lands in trimmed footage or leaves too little time for speech.

> **A line that comes late.** If something has to happen first (a character walks in, then speaks), set **Line starts at** to the second where the line should begin, for example `4`. The character keeps their lips closed until then. The time has to fall inside the clip. Changing it means the shot needs rendering again.

### Two ways to make speech

| Source | What happens | Best for |
| --- | --- | --- |
| **H3 native speech** | The video model speaks the line itself while it makes the picture, matching lips and sound. If the character has a reference voice, it's used. Otherwise the model invents a voice that fits. | Most shots, and the simplest option. |
| **Recording** | Storyboard records the line separately in the character's cloned voice and mixes it over the clip. | When you must hear a particular cloned voice exactly. |

With **Recording**, click **Generate** to hear the line straight away, *before* you render the video. That is the quick way to find out whether the voice, wording and length work. You can change the line and regenerate in seconds, without redoing a video that took half an hour. **Keep this take** accepts a line you like.

> **Does the line fit?** If the spoken line is longer than the shot, Storyboard warns you. Lengthen the shot or shorten the line.

![Camera and dialogue wording help in the prompt guide](images/user-guide/guide-dialogue.png)

The **Dialogue & sound** tab of the Prompt guide has ready-made wording for speech and sound cues.

---

## 7. Sound and music

There are three layers of sound. Think of them as a mix.

| Layer | Where | What it is |
| --- | --- | --- |
| **Background sound effects** | Left column | Ambience under every clip (wind, traffic, hum). |
| **Sound accents** | The **Sound accents** tab on a shot | Brief sounds for one shot only: a door slam, footsteps, a glass breaking. |
| **Soundtrack** | **⚙ Settings → Soundtrack** | One piece of music under the whole finished video. |
| **Sound effects** | The **Sound effects** tab on a shot | Your own audio files (a clap, a door slam) laid over everything in the final cut, at an exact time. |

![The Sound accents tab](images/user-guide/tab-sound.png)

For sound accents, say *what* makes the sound and *when*. For example, "a sharp metallic click as the door locks, then a short echo". Don't put speech here.

For approximate timing in H3's structured Ref2VA prompt, put each timed accent on its own line, for example `[00:02.400] A distant siren passes outside.` Measure from the start of the untrimmed clip. Storyboard puts these cues in the shot description and leaves untimed notes in the soundscape. If a time falls outside the clip, Storyboard keeps the sound description as an untimed note.

### Sound effects over the soundtrack

Sound accents are words H3 turns into sound while it renders, so their timing is H3's guess, and in a music video the shot's own audio is usually muted anyway. For a sound that must land on an exact moment, use the shot's **Sound effects** tab:

1. Choose **Add a sound effect** and pick an audio file (WAV or MP3).
2. Set **Starts at** to the second in the shot's clip where the sound should begin, as the shot's own player shows it. For a clap, use the frame where the hands first touch.
3. Set **Volume** (1 = as recorded).

Effects are mixed on top of the shot's audio and the soundtrack when you make the final video. Adding, moving or removing one never re-renders the shot, and it works on a locked shot too. Each effect belongs to its shot, so it stays on its action when shots are trimmed or moved. An effect whose time falls in a trimmed-off part of the clip is left out, and the assembly log says so.

### Adding music

Go to **⚙ Settings → Soundtrack**. Turn on **Add a soundtrack to the final cut**, then choose:

- **Generate** a piece from a description of genre, instruments, mood and tempo, or
- **Use my own audio file**.

![The Soundtrack settings](images/user-guide/settings-soundtrack.png)

Once you have uploaded your own file, a small player appears under it, so you can listen to it without leaving Settings.

The generator doesn't know film or composer names. Write "slow, tense strings and a low pulse", not "like a famous film theme". The **Rewrite** button turns a reference like that into a proper description.

Under **Mix** you can set the music volume and switch on **Duck the music under dialogue**, which lowers the music whenever someone speaks.

> **Mute a shot's own audio.** If a shot's built-in sound clashes with your music, open that shot's trim settings and switch on **Mute this shot's audio in the final cut** ([section 12](#12-shot-controls-length-quality-and-seeds)).

### Music videos: singing to your song

Song timing follows the frames kept in the final cut. For example, H3 generates 39 frames for a request of 30. Trim 9 frames (0.375 seconds) from the end to keep exactly 30. If you trim the beginning, count **Line starts at** from the original clip start, including the trimmed time.

With **Use my own audio file**, switch on **Scenes with a line sing to this soundtrack (lip-sync)**. Each scene that has lyrics in Dialogue with **H3 native speech**, and has **Mute this shot's audio in the final cut** switched on, is then rendered against its own part of the song, so the singer's lips follow the real vocal instead of a tune H3 makes up.

- Lay the scenes out so their lengths add up along the song, and put in each scene's Dialogue the words sung in that part of it.
- Muting is what marks a scene as singing. Its clip carries its part of the song, and the soundtrack plays the whole song over the cut, so the clip's own audio has to stay out.
- A scene whose audio is not muted keeps its line as ordinary speech, for example a spoken greeting over the intro.
- Scenes with an empty Dialogue are not affected: nobody sings in them.
- A part of the song sung by someone who is not in the cast (a chorus of dancers) can still be performed: set the scene's `songVocalBy` (for example "the women dancers") and `songVocalWords` (the words) through the API or a board script. The scene is rendered against its part of the song, those people sing it, and the cast keep their lips closed. There is no control for this in the window yet.
- If a scene starts well before its vocal comes in (the lights go down, then the last line), set **Line starts at** on its Dialogue tab to the second where the singing begins. The singer keeps their lips closed until then. Leave it at 0 when the scene starts just before its first word.
- A scene's part of the song depends on the length and trims of every scene before it. Change an earlier scene and the later singing scenes show as changed and need rendering again.

This needs MiniMax H3 with at least one picture in the scene, such as a cast portrait. It guides the performance; check the lips on a short scene before rendering a whole video.

---

## 8. Camera and framing

Click the **Storyboard** logo at the top left to open the **Prompt guide**. It has four tabs, with pictures and wording you can copy straight into a shot.

| Tab | What you'll find |
| --- | --- |
| **Framing** | Camera height (overhead to ground level) and shot size (extreme close-up to full shot). |
| **Camera movement** | Dolly, pedestal, truck, pan, tilt and roll, with a diagram for each. |
| **Writing the prompt** | How to describe a move, with copy-and-paste examples. |
| **Dialogue & sound** | Templates for speech, voice direction and sound accents. |

![Camera movements: dolly, pedestal, truck, pan, tilt, roll](images/user-guide/guide-camera-movement.png)

Click **Copy direction** on any example, paste it into your shot prompt, then change the details to suit your scene.

### What makes a good shot prompt

1. **Start with the opening picture.** Shot size, camera height, where the subject is.
2. **Then one camera move.** Say it as an action: "The camera pans from screen left to screen right, slowly."
3. **Say which way, and how much.** Direction, speed (slow or fast) and size of the move.
4. **Say how it ends** if you need a specific final frame.

> **Left and right.** Always say "screen left" or "screen right", and say whether it's the *camera* or the *subject* that moves. "Pan left" and "the subject walks left" are different things, and the model can mix them up. If a move comes out the wrong way round, rewrite it in terms of what the viewer sees: "the scene drifts toward the right edge".

> **Keep similar moves apart.** A *zoom* changes the lens. A *push in* moves the camera forward. A *pan* turns the camera in place. A *truck* slides it sideways.

![Framing guide](images/user-guide/guide-framing.png)

![Writing the prompt](images/user-guide/guide-prompting.png)

---

## 9. Rewrite: let the AI polish your words

Wherever you see a **Rewrite** button (for the scene description, render style and background sound it is in the window that opens when you click the box), an AI assistant will turn your rough words into a better prompt. It is available on the scene description, background sound, shot prompt, sound accents, dialogue and character description. Each field has its own style, so a rewrite of a shot prompt won't start describing characters.

> Rewrite needs the language model add-on. If the button is greyed out, hover over it to see why.

Rewrites are **proposals**. Your text is never replaced until you say so.

![A proposed rewrite with Use this and Discard](images/user-guide/rewrite-proposal.png)

1. Click **Rewrite**. Wait a moment. Big local models can take about a minute.
2. Read the **Proposed rewrite** that appears under your text.
3. Click **Use this** to accept it, or **Discard** to keep your own words.

*This is an example proposal.*

Choose which AI does the rewriting under **⚙ Settings → General → Prompt rewriting**.

---

## 10. Fine-tuning with the Storyboard AD and /refine

The **Storyboard AD** (assistant director) is a chat assistant that knows your whole project. Open it with the **STORYBOARD AD** tab on the right edge.

### Director’s notes and continuity

Open **Director’s notes** in the AD panel. Pick the project, the selected scene or a cast member. Write up to 1,200 characters per entry. These notes survive **New chat**. They are saved with the board and leave existing renders current. You can also ask the AD to remember something, inspect its proposed change, then choose **Apply**. To put that direction on screen, ask for a prompt revision.

- **Project** — “Keep the camera on the audience side of the stage. The choir answers from screen right.”
- **Cast** — “Gwen holds the microphone in her right hand. Her left hand is free to gesture.”
- **Scene** — “Open on Gwen looking screen right. Hold the last beat for the choir response.”

The AD automatically checks MiniMax H3 prompts on each chat turn. Select a scene or mention it by number to give the AD its assembled render prompt, reference roles and kept time range. It scans the rest of the board for common gaps and checks proposed edits again. Portraits identify performers. An opening frame can also establish their positions.

Try “What could H3 get wrong in this scene? Show the smallest fix.” The AD checks framing, movement, camera direction, continuity and vocal timing. A warning is a reason to inspect the shot. Only playback can confirm the result.

Select a scene and send `/continuity` to check the incoming cut. The AD reads the selected prompt and its source, following a chained start frame across cutaways. It checks position, facing, pose, wardrobe and props. The first check may take two extra model calls. Later checks reuse unchanged readings. A vision model can also compare stills from the kept portions of both clips.

For music videos, ask “Check the vocal entrance against the kept frames and flag any cut through a lyric.” When a matching word analysis exists, the AD receives approximate clip-relative word times for the scenes under review. Ask the AD to analyse the song first if needed. Check the actual mouth movements in playback.


### What you can ask the AD

The AD also knows the image/video library, **Add viewpoint**, scene import and reference singing. For example: “Use the Christmas video to replace the woman with Edyta and the man with Peter, and follow the reference singing and lip-sync.” It can propose the prompt, Cast selection, known reference attachments and singing setting for review.

“Split this video into scenes using this scene as the template” lets the AD open the same import dialog as **Import scenes from video…**. Review **Preview split** and press **Create scenes** there; opening the dialog does not create or render scenes. The AD sees imported source ranges and trims and is instructed to preserve them. With a vision-capable model it receives sampled reference-video stills, which support visual comparison but cannot establish lyric transcription or precise lip-sync.

- "Review the board for continuity."
- "Rewrite shot 4 to be more tense."
- "Add a shot where Mara walks into the café."
- "In shot 5, make the line start two seconds in."
- "What's wrong with shot 7?"
- "Add a half-second crossfade into shots 4 and 6, and fade the last shot out to black."
- "Listen to the soundtrack. Where does the trumpet play, and are my instrument close-ups on the right parts of the song?"
- "Check the lip-sync: is every singing scene on its own words?"

**A stray voice before the line.** H3 often opens a spoken scene with a scrap of voice-like noise, up to about half a second before the real line. Assembling the final video takes it out. In a scene with no other sound that moment is simply silenced. In a scene with rain, music or effects, the voice is separated from the background and only the scrap is removed, which needs the optional listener add-on (`setup/add.sh listener`) and takes a second or two per scene the first time. The assembly log names each scene it cleaned. The scene's own clip is not changed, so you can still hear the scrap when you play a scene by itself.

**Listening to the soundtrack.** With the optional listener add-on (`setup/add.sh listener`, about 470 MB), the AD can hear the board's soundtrack instead of guessing from the lyric sheet. It splits the song into vocals, drums, bass, guitar, piano and one track for every other instrument together, then reports where each sound you asked about plays, where it is loudest, where it plays with no singing over it, and how much of each scene it covers. The first listen to a song takes about a minute; after that the result is kept in the project's `work/listen/` folder. Two limits: an instrument with no track of its own (a trumpet, a saxophone, strings) is timed by the shared track, so the AD cannot tell a trumpet from a saxophone by ear and takes the name from the song's description; and piano comping is often filed under guitar. The AD can tell you which scenes sit on the wrong part of the song, change what a scene shows, or swap two scenes' places (below).

**Hearing the words.** On a board that sings to its soundtrack, the AD can hear which words are sung where. Ask it to check the timing or the lip-sync, or ask it to retime, split or add scenes, and it writes the song's words down with their times, using Whisper, which Storyboard already installs. It then sets them against the board: for each scene, the line it was given and the words actually sung in its stretch. It marks any singing scene whose line is not sung there and says where that line is sung, and it says whether the scenes cover the whole song. The first time takes about a minute (on the CPU, so it can run during a render); after that the words are kept in the project's `work/listen/` folder. Whisper can mishear a word ("pack it up" for "back it up") and often misses a backing choir's short echoes, so a choir scene with no words heard is not by itself a problem. The AD can't watch your rendered clips: this checks the layout, not the lips in a clip.

**When scenes slide against the song.** On a board that sings to its soundtrack, any change the AD proposes that moves later scenes along the song says so on the Apply card: from which scene on, by how much, which of those scenes perform to the song, and which already rendered ones will need rendering again. That covers a scene made shorter or longer as well as an added one. To change one scene without moving the rest, change a neighbour by the opposite amount, or add a scene to fill the gap.

**Inserting a scene.** Say where a new scene goes ("add a scene between 4 and 5", "insert two scenes after the chorus") and the AD proposes it there; the Apply card names the two scenes it goes between. Without a place, it goes at the end. The scenes after it move up one number and their clips, takes and frames move with them, locked scenes included, so nothing is rendered again just because it moved. On a board with a soundtrack every later scene then starts later in the song: the AD tells you before you apply it, and rendered scenes that sing or play to the song are marked for rendering again. To keep the rest in time, ask the AD to make room by trimming the scene before. Scenes can't be inserted while something is rendering. The board as it was before is kept in the project's `work/board-backups/` folder.

**Deleting and reordering scenes.** Ask the AD to delete scenes ("delete scenes 4 and 7"), move them ("move scene 6 after scene 2") or put the whole board in a new order. The Apply card names every scene it will delete or move. The other scenes are renumbered and their clips, takes and frames move with them. A deleted scene's rendered files are kept in the project's `work/deleted-scenes/` folder, and the board as it was before in `work/board-backups/`, but there is no undo button. Nothing is deleted or moved if that would delete or renumber a locked scene, or while this board is rendering. The AD warns you when a scene starts from the last frame of one that is deleted or moved after it. On a board with a soundtrack, deleting or moving a scene slides the scenes after it along the song, and the card says so.

**Swapping two scenes.** Ask the AD to swap two rendered scenes, or to move one on a board with a soundtrack, and it proposes a swap: the two scenes change places in the cut and their clips, takes and frames move with them, so nothing is rendered again just because it moved. On a board with a soundtrack each scene takes the length of the place it moves into (its trims are reset to fit), so no other scene moves against the song; without a soundtrack the two keep their own lengths. A swap is refused, with the reason, when either scene is locked, when either is part of a chain (a scene that starts from the previous scene's last frame), or when a clip is shorter than the place it would have to fill. A scene that sings or plays to the song was performed for its old stretch, so after a swap it is marked for rendering again; silent cutaways are not. The final video is marked out of date, and the board as it was before the swap is kept in the project's `work/board-backups/` folder. Swapping the same two scenes again puts them back, though trims the swap reset are not restored.

**Settings.** The AD can also change what you would otherwise set by hand in Settings: frame size, video engine, steps, draft mode, the stills size and style, whether the soundscape goes into each scene, the soundtrack (on or off, generated or your own file, the music prompt and seed, lip-sync, volume and ducking, leaving music out of each scene), the final cut's title, the 1080p export and upscaling (including how much of the raw render is mixed into SeedVR2's clips). In a scene it can choose who speaks the line, whether a dialogue take is mixed with the clip's own sound or replaces it, chain the start frame from an earlier scene's last frame, and move, re-level or remove sound effects (including on a locked scene, since effects are mixed into the cut, not rendered). It can correct a cast member's voice-clip transcript. When a proposed setting would make rendered scenes out of date (frame size, engine, steps, draft, soundscape-in-scenes, music-in-scenes), the Apply card says how many will need rendering again. Some things stay with you: uploading or choosing the song file, adding a new sound-effect file, which engine makes the music, the voice engine, the AD's own model, and locking or unlocking scenes.

The AD never changes your project on its own. Its suggested edits arrive as a card with **Apply changes** and **Discard**. It can't start renders or record voices. It will point you at the right button instead.

### /refine: let the computer test and improve a shot

Sometimes a shot comes out *almost* right: the dog is on the wrong side, or the camera doesn't move. **/refine** does the trial and error for you.

In the AD chat, type `/refine`, then the shot and what should be true. For example:

`/refine scene 1 Mara runs past Elias from right to left`

![Typing /refine in the AD chat](images/user-guide/refine-typed.png)

You can also write it in plain words: "draft scene 3, review the clip, then adjust the prompt until the dog is on the left, up to 4 attempts".

**What happens next:**

1. **Checklist.** The AD turns your request into a short list of things a single frame can show (up to eight), and marks the **critical** ones, the things the shot is wrong without. You'll see this on a **Start** card. You can edit the list and the number of attempts before you click **Start refine**. Start a line with `!` to make it critical. Starting uses your Mac's graphics power, so it never starts by itself.
2. **Draft.** It renders a quick, rough version of the shot. Your real clip is not touched.
3. **Review.** It looks at pictures from the draft and marks each check as met or not met.
4. **Adjust.** For anything that failed, it rewrites the prompt and tries again. It is told which checks already passed and to leave the sentences behind them exactly as written, so a fix shouldn't disturb what was working.

It stops when every **critical** check is met, when it runs out of attempts (3 by default, at most 8), or when you click **Stop**. A clip that scores 92% but misses a critical check does not count as a pass, so it keeps going. If the AD has no new idea for the prompt, it is asked again more firmly, and if that fails it tries the same prompt on a new seed.

![The Start card, with the checklist and critical checks marked with !](images/user-guide/refine-start.png)

> **Which checks should be critical?** The things you would reject the shot for, such as the continuity problem you started `/refine` to fix. Keep it to one to three. If everything is critical, nothing is.

#### Reading the results

Each checklist item has a mark beside it:

| Mark | Meaning |
| --- | --- |
| **✓** green tick | The draft met this check. |
| **✗** red cross | The draft did not meet it. The reason the AD gave is shown next to it. |
| **·** grey dot | Not reviewed yet. |
| **critical** tag | A check the run will not stop without. Each attempt also shows how many critical checks it met, such as **1/2 critical**, in red while any are missed. |
| **new seed** tag | The prompt could not be improved, so that attempt used the same words on a different seed. |

![A finished /refine run, with ticks and crosses](images/user-guide/refine-result.png)

*An example result.* The top **Checklist** shows how the *latest* attempt did. Every attempt has its own score and its own list, so you can see what each try fixed. Open **Play draft** to watch an attempt, and **Prompt** to read the words it used. **Changes from #N** shows exactly what an attempt changed: words removed are struck through in red and words added are in green. If most of the earlier prompt was rewritten, it says so, which is your cue to check that nothing that was working got lost.

#### Keeping the result

Your shot is **not** changed during a run. At the end you get the best-scoring prompt as an **Apply / Discard** card, or use **Update scene with this prompt** beside an attempt you prefer. After applying it, **render the shot for real**, because the shot now shows as *Changed*.

> **Good to know.** /refine needs an AI that can look at pictures. If you see "the model's review was unreadable", the AD's model can't read images. Smaller models can also be generous or inconsistent on fine detail, so treat a pass as a strong hint and **always watch the clip**. Only one job runs at a time, so a refine run waits for any render that's already going.

---

## 11. Pictures to guide a shot

Pictures keep your film looking consistent. They live in the shot editor, below the prompt.

![Start and end frames](images/user-guide/start-end-frames.png)

| Control | What it does |
| --- | --- |
| **Start frame** and **End frame** | Pictures the shot should open from and aim towards. By default, H3 uses them as visual guidance. |
| **Use native H3 frames for continuity** | With h3.c, turn this on for a continuous action with only a start or end frame, or both. FL2VA takes the images directly, centre-cropped to the canvas. Inspect the cut for framing and motion. Extra pictures, tagged anchors, video, cloned voices and soundtrack sync keep Ref2VA active. |
| **Chain start frame from…** | Starts this shot from the last picture of an earlier shot, which keeps the action continuous. |
| **Reference images** | Extra pictures for props, locations or costumes. |
| **Style references** (left column) | A library of pictures for the overall look. Add one to a shot to include it in that shot's render. |

![Reference images](images/user-guide/reference-images.png)

**Tag a reference image** with a name such as `@vr-headset`, then use that tag in your prompt to point at it directly.

![Style references](images/user-guide/style-references.png)

When you click **+** to choose a style reference, start frame or character picture, the picker shows your project's images twelve at a time, as large thumbnails with their pixel size. Tick the boxes to select several images, or hold **Shift** and click to select a whole range (⌘ or Ctrl-click toggles one); then add them together or delete them in one go. Use **Prev** and **Next** to move through the pages, and **Show … from other projects** to browse pictures from your other projects (picking one copies it in). The files `/refine` and **Compare seeds** make while they work are kept out of the picker.

There's a limit to how many pictures and voice clips one shot can use, and Storyboard checks this before rendering. Characters, style pictures and references all count toward it, so keep only what the shot needs.

**Create Image** (top of the shot editor) makes a picture of a shot's opening frame, which is a cheap way to check composition before you commit to a video. It needs the image add-on.

![The Image tab](images/user-guide/output-image.png)

---

### Creating scenes from a whole reference video

Click **Import scenes from video…** above the storyboard strip, then select or upload a reference video. This feature requires MiniMax H3 and FFmpeg; it runs locally and does not render generated video.

1. Choose **Detect camera cuts** (default) or **Split by length only**.
2. Set the maximum scene length, from **4 to 15 seconds** (default 8). The cut threshold defaults to **0.15**; lower it to find more cuts, or raise it to find fewer. **Group shots shorter than** defaults to **0**, preserving every detected cut, including rapid close-ups. Increase it only when you want brief shots or flashes grouped together. A black lead-in stays with the first visible shot; long takes are split further.
3. Click **Preview split**. Review the start/end times and lengths; each scene number seeks the source player to that boundary and playback pauses at its end. Adjust the split settings and preview again if needed; this clears per-scene review edits.
4. **Reuse the selected scene’s Cast, identity scope and image references** shares only those settings. The Shot prompt and singing setting are not copied. Open **Review scene** on each preview row to enter its own Shot prompt, select its visible Cast and enable **Follow reference singing / lip-sync** where appropriate. Describe shot size, positions, setting, background people and which performers sing or listen. Singing starts off. The detector finds cuts; it does not identify people or analyse singing. Blank prompts receive neutral reference-following directions.
5. Click **Create scenes**. Progress appears while the clips are prepared. New scenes are appended; existing scenes stay in place. Each new scene has its own reference clip, thumbnail, duration and trim. Dialogue, generated clips, fades and previous video references are not copied.

The new scenes cover the source on a 24 fps timeline (within half a frame of the source duration). H3 renders only particular frame counts, so the importer rounds each render length up and trims the excess from the assembled cut. Video references are padded to complete H3 frame chunks, with a minimum of **56 frames (2.33 seconds)**, retaining their audio and holding the final frame. This prevents H3’s reference-frame rounding from shortening a nominal two-second clip below its audio minimum. The render is padded too, and automatic trims remove the extra time from the assembled cut. The original source stays unchanged. Rendering each shot remains a separate step, and reference motion is generative guidance rather than an exact reconstruction. The importer accepts sources from 2 seconds to 30 minutes and up to 400 resulting scenes; uploaded files retain the 32 MB limit.

### Recreating a shot with a reference video

The **Style references** library accepts images and videos through **+ → Upload new…** or drag and drop. To attach a library image or video to a scene, click **Add viewpoint** in **Shot prompt → References**. Choose a video with **Use video**, or select several files with the checkboxes and click **Add**. Add viewpoint also accepts drag and drop. Attached videos have playback and removal controls in the same References panel. Library files are only sent when attached to a shot.

Through **Add viewpoint → Upload new…**, upload a short MP4, MOV, WebM, MKV or M4V clip (up to three per shot, 32 MB each). Each clip has a player and a **Remove** button. This requires the **MiniMax H3** engine, through either vpipe or h3.c. Other engines refuse rendering with video references attached.

Describe your changes in **that shot’s prompt**. For example:

> Follow <Video 1>’s camera movement and action. Replace the lead performer with Maya from Cast. Keep the street setting and lighting. Maya wears a red jacket.

Define the new character’s portrait and persistent appearance in **Cast**, and select them for the shot. Put directions shared by every shot in the scene description; use each shot’s prompt for its own replacements and action. Split a longer music video into short clips and attach the corresponding clip to each shot.

**Video recreation** in the project sidebar enables video import and reference-performance controls across all scenes. New projects start with it off, keeping the interface focused on regular storyboarding. Existing video projects keep it on. Switching it off hides those controls and excludes video references, reference singing and Cast appearance scope from future renders, retaining the saved files and selections. Shot prompts, imported scenes and their trim settings remain as written.

After reviewing imported scenes, click **Recreate source…** beside **Import scenes from video…**. The workflow checks that all scenes cover the same original video in order. Choose Akatz or Head Swap and **8 steps — fast review** or **16 steps — full model**, then **Prepare workflow** or **Prepare and render**. Existing clips and board settings are backed up in the project's `recreation-backups` folder before changes.

Preparation keeps scene-specific prompts and Cast selections, restores source padding trims and hard cuts, and extracts one continuous original soundtrack. Generated scene audio is muted, soundtrack volume is full, and assembly adds no fades, ducking or limiting to that track. **Keep original reference — no Cast replacement** preserves Cast-free cutaways. Successful current adapter takes are reused; rendering resumes missing or changed scenes. Stop uses the usual render controls, and another Render resumes the batch. Source-timing lock refuses a partial assembly or changed timing, preventing missing scenes from shifting the music. This protects timing and audio continuity; generative character replacement and visible mouth movements still need review.

**Protect source outside tracked heads (experimental)** is available when the required tools and scene head maps have been prepared. **Preview head map…** shows the editable regions over the source clip. The renderer uses one Cast identity per pass and restores original pixels outside those regions. Face, hair, head and makeup can be selected; body, clothing and jewellery must remain from the source for this option. Intro caption replacement can change the original name graphic. Check a short sample first: wide-shot tests can retain the original identities, and occlusions and head edges can show artifacts. A successful render check verifies files and frames, not identity likeness or lip sync. This option is off by default.


Imported trims are stored in seconds; the Trim controls display frames. A migration repairs padding trims written as frame counts by the original importer when their values exactly match the recorded padding. Manually changed trims remain untouched.

In **References → Replacement adapter**, choose **Standard H3 references**, **H3 Head Swap LoRA**, or **Akatz Character Swap V1.5 LoRA**. Installed adapters run through vpipe even when ordinary shots use h3.c. Head Swap prepares an aligned source guide and is intended for head replacement; Akatz uses the native video-reference path. Both remain experimental, particularly with several people in one frame. With Draft off, 8 steps uses an installed matching eight-step vpipe Turbo adapter; 16 steps uses the full model. Draft mode can override the requested step count. Adapter files are registered by ID in `h3RecreationAdapters` in `server-config.json`. Turning Video recreation off disables the adapter along with the video controls.

In each scene’s References panel, **Cast identity scope** offers seven checkboxes: **Face, Hair, Head shape, Body, Clothing, Jewellery and Makeup**. Checked attributes come from Cast; unchecked attributes follow the reference performer. For face/hair/head-only replacement, check Face, Hair and Head shape and leave the other boxes unchecked. Clearing every box retains the original performer’s appearance. Existing scenes keep their previous scope, and imported scenes inherit the template’s selections. Partial selections omit conflicting full Cast descriptions from the render prompt. It is a prompt scope, not face tracking or a guaranteed identity replacement. Source faces and Cast portraits can still compete; verify one short scene before a batch.

For a music performance, turn on **Follow reference singing and lip-sync** in the scene’s References panel and leave Dialogue empty. H3 then receives instructions to follow the reference vocals and visible mouth movements, instead of the usual no-vocals instruction for an empty Dialogue field. This guides generation; it does not guarantee exact lyric timing.

Videos guide generation; they do not lock the original choreography, timing or faces. A clip’s embedded soundtrack also guides the generated sound. To use your original song unchanged, add it in **Settings → Soundtrack** and mute each shot’s audio in the final cut. Sketch preview stylizes still-image references only; a video reference retains its original appearance. Ref2VA accepts up to 9 images, 3 videos and 3 audio tracks, 12 references in total; embedded audio also counts toward the model’s audio limits.

## 12. Shot controls: length, quality and seeds

Scroll down the shot editor for the finer controls.

### Parameters

![Shot parameters](images/user-guide/parameters.png)

| Control | What it does |
| --- | --- |
| **Duration** | How long the clip is. Longer clips take much longer to render. |
| **Steps** | Quality versus speed. More steps look better but take longer. 16 to 20 is a good final setting. |
| **Seed** | A number that decides the random "roll of the dice". The same seed with the same words gives the same result. |
| **Length check** → **Estimate length** | Checks that the action and dialogue fit in the time you've given. |

### Versions: trying other settings without losing a clip

When you change only *how* a scene is rendered and render it again, the clip it had is kept. That covers the frame size, steps, seed, draft mode and video engine. Set it back, say from 20 steps to 16, and the 16-step clip returns at once, with no render. Changing the project's frame size back does the same for every scene that has a clip at that size, and **Render all** skips those scenes.

A scene with kept clips has a **Versions** button under its clip. It plays them side by side, each labelled with its recorded model, size, steps and seed. **Use this version** makes one the scene's clip and sets its steps and seed. A clip in another frame size can be played there, but to use it, switch the project back to that size. **Delete** removes one for good.

Changing *what* is in the scene is different: the prompt, dialogue, cast, references, length, or the part of the song it performs to. A successful render of the edited scene clears outdated versions for that model. Clips from other models stay in **Versions**. Switching the video engine back restores the matching clip, or the latest clip from that model with a changed-inputs warning if the scene has been edited. Until then, undoing the change brings the clip back. If a render fails or you stop it, the scene gets the clip it had before.

The upscaled copy of a clip is kept with it. Archiving a project deletes its kept versions.

### Compare seeds

If a shot looks wrong, ask whether the *prompt* is the problem or you just had a bad roll.

![Compare seeds](images/user-guide/compare-seeds.png)

Choose how many seeds to try and click **Render 4 seeds** (the number follows your choice). Storyboard renders the same shot several times with only the seed changed. If most takes show the same problem, fix the prompt. If only some do, pick a good one. Your existing clip isn't touched until you pick a take.

### Trim and fades for the final cut

![Trim and mute](images/user-guide/trim.png)

Remove frames from the start or end of a shot (24 frames is one second) to cut a clip down when you join them. You can also mute a shot's own audio in the final video.

Each shot also has its own fades, in seconds (0 means off):

| Setting | What it does |
| --- | --- |
| **Fade in from black** | The shot starts black and fades up. Its sound fades up with it. |
| **Fade out to black** | The shot fades down to black at its end. Its sound fades with it. |
| **Crossfade from the previous shot** | The shot blends in from the one before it over its first seconds, using the footage trimmed from the end of the previous shot. The dissolve shortens to fit that footage. With fewer than two spare frames, Storyboard uses a straight cut. Every scene keeps its place in the song. |

Put a fade in on your first shot and a fade out on your last for a classic open and close. Enable **Fade picture only** on a shot to keep its audio and the soundtrack playing through its fades to and from black. These settings only change the final video, so you can adjust them and click **Re-Assemble** without rendering again.

### Assembly filters

Open **Settings → Video → Assembly filter** to choose a picture effect for the whole cut. **Old TV Grain & Scratches** adds grain, intermittent vertical scratches, and brief dust specks of varying sizes up to 5 pixels across while retaining the clip's colour grade. Adjust **Grain & wear** to set the strength, or set it to zero to turn off the texture. Choose a rendered scene and click **Generate test clip** to preview the same filter as a short video. The preview is saved as `work/filter-preview.mp4` in the project. **Re-Assemble** applies the selected filter after any AI upscaling, final resize, and title overlay. The grain and speck sizes are measured in final output pixels.

To make a filter plugin, copy [the Old TV Grain & Scratches recipe](../server/video_filter_plugins/old-tv.json) into `_video_filters` in your Storyboard projects folder, give the JSON file a lowercase name with hyphens such as `soft-monochrome.json`, and edit its label and stages. Reopen Project Settings to see it in the picker. The filename without `.json` is the filter ID. Use a unique ID, since built-in filters take precedence.

Recipes use `"schema": 1`, a `label`, and up to eight FFmpeg stages in order. The optional `amount` object gives the slider a label and a default integer from 0 to 100. A stage has a `filter` and an `options` object. A stage can set `amountScale` from 0 to 1 to scale `$amount` before rounding to a whole number. Set `amountExponent` from 1 to 4 to make low slider settings gentler relative to high settings. The default of 1 gives a linear response. These picture operations preserve the cut's length and audio.

| Stage | Supported options |
| --- | --- |
| `eq` | `brightness` from −1 to 1, `contrast` and `saturation` from 0 to 3, `gamma` from 0.1 to 3 |
| `gblur` | `sigma` from 0 to 4 |
| `unsharp` | `luma_amount` from −2 to 2 |
| `noise` | `c0s` from 0 to 100 (integer luminance grain or `"$amount"`), `c0f` chosen from `t`, `u`, `t+u`, `a+t`, `p+t` |
| `film_wear` | `strength` from 0 to 100 (integer scratch and dust intensity or `"$amount"`) |

### Publishing

Open **Settings → Publishing → Title overlay** to add a channel title and choose its position. The 1080p export option appears here for supported frame sizes.

Turn on **Settings → Publishing → YouTube export → Create YouTube copy** to save `final-youtube.mp4` alongside `final.mp4` after a complete assembly. **Download YouTube copy** appears below the assembled video. The copy uses the same resolution, frame rate, effects and soundtrack, with a capped H.264 bitrate and an MP4 formatted for upload.

### Lock a shot

Click **Lock** at the top of the editor when a shot is right. A locked shot can't be edited, re-rendered or changed by Render all, the AD or project-wide settings. Click **Unlock** to change it.

There is one lock button. It reads **Lock Scene** or **Unlock Scene** depending on the scene you're on, and clicking it opens a short menu: lock or unlock this scene, **Lock all scenes**, or **Unlock all scenes**. Choose **Lock all scenes** once a cut is final, or **Unlock all scenes** to open everything up again. Each option shows how many scenes it would change and is greyed out when it would change none. Unlocking all asks you to confirm first, because **Render all** will then re-render any scene that has changed since it was rendered. A scene that is rendering at that moment is left unlocked.

---

## 13. Rendering, reviewing and finishing

### Render one shot or all of them

| Button | Does |
| --- | --- |
| **Render this shot** | Renders only the selected shot. |
| **▶ Render all** | Renders every shot that is new or **Changed**, and skips those that are up to date. It then joins them. The header says how many shots it will do before you press it. |
| **Stop** | Stops the current render. |

A shot takes from a few minutes to well over half an hour, depending on its length and your Mac. Close big apps, use **Render drafts** while you experiment, and keep the Mac plugged in.

**Batch Render** lets you tick several projects and render them one after another, from the top of the list down. Drag a project up or down to change the order. Each uses its own saved settings.

![Batch Render](images/user-guide/batch-render.png)

### Watch the progress

On the right, a row of steps lights up as the shot moves through **Preparing**, **References**, **Generating**, **Developing**, **Voice**, **Checking** and **Done**. Under it, **Details** shows the model, time taken and how hard your Mac is working. **Backend output** shows the technical log, which is useful if you need to ask for help.

### Review the output

| Tab | Shows |
| --- | --- |
| **Image** | The still from Create Image. |
| **Scene Clip** | The selected shot's video. **Download clip** saves it. |
| **Final Video** | Every shot joined in order. |

Both video players display hours, minutes, seconds and frames at 24 fps. **Final Video → Current cut timing sheet** shows the start, exclusive end and duration of each rendered scene in the saved cut, including trims. Use these times when recording a matching overlay.

In **Scene Clip**, seek to a frame and click **Preview composite frame**. The first attached reference image supplies the initial replacement. You can also choose a local image or video. A video uses the scene playhead relative to its trim-in and repeats when shorter. Adjust **Green tolerance**, or select **Keep a rectangular inset** and drag over the part of the original frame to retain. **Save preview PNG** exports that single frame.

If a render looks suspect, Storyboard says so rather than hiding it. A shot is only marked **Done** if it finished cleanly *and* made everything it should.

**Keep this take** marks a render as current without rendering it again. Use it when you know a shot is fine even though its record looks out of date.

### Make the final video

To add a board-wide replacement, open **Final Video → Global video overlay**, choose a video and select **Replace full frame** or **Replace green screen**. Click **Re-Assemble**. For a green screen, set **Green tolerance** to the value that looked right in **Preview composite frame**; both use the same key. If the scenes show a presenter in a rectangular box on green, tick **Floating picture-in-picture box** to lift that box off the screen: it gets rounded corners, a border and a shadow, with the overlay visible all the way round. Set its size, corners, gap to the edges, border and shadow with the sliders. The box is found in each scene by itself; a scene without one keeps the ordinary green-screen key. An overlay with a different shape from the project is shown whole, with black bars. If the overlay is larger than the project, turn on **Assemble at this video's size** to make the final video as large as the overlay, up to 4K. Small text then stays sharp, and no scene is rendered again. The overlay plays once from the first frame of the cut across scene boundaries. The storyboard audio continues underneath, and the original picture resumes if the overlay ends first.

1. Render every shot you want.
2. Open **Final Video** and click **Re-Assemble** (or the **Re-Assemble** button in the top bar).
3. Click **Download** to save it, or **Open** to view it.

If **Upscale the final video** is on (Settings → Video) with **AI upscale**, each shot is upscaled right after it renders, and **Re-Assemble** first upscales any shot that isn't done yet. You can watch it in the **Upscaling** step. With **AI video upscale (SeedVR2)**, shots are upscaled only when you Re-Assemble (the step reads *Upscale at assembly* until then).

Shots that haven't been rendered are left out, and the video is marked **Incomplete** with the missing shots named. Fades and crossfades are set per shot, in each shot's **Trim and fades for the final cut** panel (section 12).

### Make a training video with a presenter

Use this to teach something on screen: a presenter talks in a floating box in the corner while a screen recording plays behind them. Make the presenter first. Their lines set the timing, and the recording is made to fit.

**1. Plan the words and the clicks together**

For each scene, write what the presenter says and what happens on screen while they say it. Keep to one short line and one action per scene, and leave time for the action to finish.

**2. Render the presenter on green**

1. Make a start picture in an image editor. Fill the frame with flat green (`#00B140`) and put the presenter in a rectangle with sharp edges in a lower corner. About two-fifths of the frame's width works well.
2. Add the picture as the **Start frame** of the first scene.
3. In the **Scene description**, describe the layout: plain, even green everywhere, with one rectangular box in the corner and the presenter inside it.
4. In each shot prompt, say that the green and the box stay exactly the same from start to finish, and that all movement stays inside the box.
5. Use the same original picture as the **Start frame** of every later scene. Do not use **Chain start frame from…** here: each chained scene starts from a rendered frame, so the picture gets darker from scene to scene.
6. Check the words, voice and lip-sync, then lock each scene you are happy with. If a scene's length changes later, the recording has to change too.

**3. Measure the cut**

1. Trim the scenes if you need to, then open **Final Video → Current cut timing sheet**. It lists each scene's start, end and duration as hours, minutes, seconds and frames, at 24 fps.
2. Play each scene and note when the important words are spoken. The sheet gives you the scene times, not the words.

**4. Record the screen**

Use any screen recorder. To repeat the same clicks exactly, script them with a browser tool such as [Playwright](https://playwright.dev). Storyboard does not make the recording for you.

- **Match the length exactly.** The recording should run for as long as the presenter scenes, at 24 fps. If it is too short, the green shows at the end. If it is too long, it can show through any green in the scenes that follow.
- **Match the shape.** Record at the project's aspect ratio to avoid black bars.
- **Keep the presenter's corner clear.** Do not click or show anything important where the box will be.
- **Show the pointer.** Playwright recordings do not include a mouse pointer, so have your script draw one.
- **Use sample projects.** To record Storyboard itself, start a second copy with its own folder, so your real projects stay out of view: `python3 -m server --port 9878 --data-dir ~/storyboard-demo`, then open **http://localhost:9878**. **Render** still starts a real render there, so leave it out of the script unless you want one.

**5. Put them together**

1. Open **Final Video → Global video overlay** and choose **Replace green screen**.
2. Tick **Floating picture-in-picture box** and turn on **Assemble at this video's size**, which keeps small text in the recording sharp. Then choose your recording.
3. Click **Re-Assemble** and watch the result. The presenter's sound is kept.
4. If a thin green line shows around the presenter, raise **Green tolerance** a little. H3 footage has worked well at 165. If parts of the presenter start to disappear, lower it.

This step only joins finished clips, so you can swap the recording or adjust the box and assemble again without rendering the presenter.

### Back up or share a project

**Export ▾** in the top bar downloads the project as a ZIP, with two choices. **Export Setup (no video)** has your words, pictures, voices, prompts and logs, so the file stays small and you can re-render anywhere. **Export All** adds the rendered clips, the final video and the soundtrack, so it can be very large. Your projects live in the `storyboard-projects` folder, one folder per project, and you can also copy that folder to back it up.

---

## 14. Settings

Open **⚙ Settings**. These settings affect the whole project, except where noted.

### General

![General settings](images/user-guide/settings-general.png)

| Section | What it's for |
| --- | --- |
| **Project** | Rename or delete the project. The project's folder is renamed with it. |
| **Storyboard data folder** | Where all projects are saved. |
| **Archive** | Moves a finished project out of the projects folder to save space. First choose an **Archive folder** (outside the projects folder) and press **Save**. **Archive this project…** shows what it keeps and how much it frees, and asks you to type the project's name. It keeps the board (every prompt, seed and setting), references, music and sound, spoken dialogue, notes and scripts, YouTube files, `final.mp4`, and each rendered scene's clip, upscale, preview frame and log (plus the frame a chained scene starts from). It deletes the scenes' other frames, upscale+raw mixes (remade at the next assembly), takes, other cut versions and media in `work/`. Each kept file is copied and checked before anything is deleted, with a progress bar, and the archive lists what was kept and removed (`ARCHIVE.json`). Archived projects are listed at the bottom of **Open** with a **Restore** button: the project comes back under its old name, its rendered scenes still rendered and upscaled. If macOS blocks the archive folder (an external drive), see [Troubleshooting](#15-troubleshooting). |
| **Prompt rewriting** | Which AI does Rewrite and powers the Storyboard AD. |
| **Render engine** | Which program makes the video. Leave it unless you've been told to change it. |

### Video

![Video settings](images/user-guide/settings-video.png)

| Setting | What it does |
| --- | --- |
| **Aspect ratio** | Shape of the picture: widescreen, square, vertical and more. |
| **Frame size** | Resolution. Smaller renders much faster. Use small sizes while you work. |
| **Upscale the final video** | Appears when the frame size is 768p. Makes the finished video bigger and sharper: 1080p, 2K or 4K. **AI upscale** (Real-ESRGAN) adds detail but works one frame at a time, so fine detail can shimmer (a 3-minute video takes about 3½ hours more). **AI video upscale (SeedVR2)** looks at whole runs of frames together, so detail holds still; it goes up to 2K, runs when you assemble, takes about 6 seconds a frame (roughly 7½ hours the first time for a 3-minute video) and needs a Mac with 128 GB of memory. Install it with `setup/add.sh seedvr2`; once installed it is the method a new board starts with. **Simple resize** is quick but only makes it bigger. |
| **Mix in the raw render** | Appears with **AI video upscale (SeedVR2)**. SeedVR2 can leave faces looking painted, as if under heavy matte make-up, so this mixes some of each scene's own render back into its upscaled clip: 50% unless you choose otherwise (25–75%, or **None** for SeedVR2 alone). It takes seconds a scene when you assemble, and changing the amount needs no new upscale or render. |
| **Default steps** | Starting quality for new shots. |
| **Render drafts** | Preview motion and sound. Switch off for your final pass. |
| **Text-only and native frame drafts** | h3.c uses the stock FL2VA model at the scene’s step count, capped at a 384 px long edge. Duration, seed and audio stay enabled. |
| **Draft quality** | Appears with **Render drafts** on when h3.c Turbo is installed, for scenes with visual references. **Rough draft**: 4 steps at half size (a 1344×768 project previews at 672×384), for story, scene order and pacing. **Detailed draft**: Turbo Fusion, 8 steps at about 960×544, for checking performance, faces, framing and lip-sync. **4-step, project size** keeps the project's frame size. Duration, audio inputs and seed stay the same. The full render is still the best quality, and can differ from any draft. |

### Audio

![Audio settings](images/user-guide/settings-audio.png)

Pick the **speech engine** for dialogue. Some engines clone voices from a clip. Others use a plain built-in voice.

### Soundtrack and Image

Soundtrack is covered in [section 7](#7-sound-and-music). The **Image** tab sets the style, size and engine used by **Create Image** (for example, a pencil-sketch look for storyboard frames).

![Image settings](images/user-guide/settings-image.png)

---

## 15. Troubleshooting

| What you see | What to try |
| --- | --- |
| **A button is greyed out** | Hover over it. The tooltip says what's missing, such as an add-on or an offline AI. |
| **Rewrite or the AD does nothing** | Check **⚙ Settings → General → Prompt rewriting** shows **Online**. If it shows offline, click **Start**. |
| **Renders are very slow** | Use **Render drafts**, a smaller frame size or a shorter shot. Close other big apps. |
| **The characters look different from shot to shot** | Give each a clear portrait and a detailed description. Tick only the characters in the shot. |
| **A character's face is wrong in one shot** | Use **Compare seeds** to see whether it's the prompt or the roll of the dice. |
| **The camera moves the wrong way** | Say "screen left" or "screen right", and describe what the viewer sees. See [section 8](#8-camera-and-framing). |
| **The voice sounds wrong** | Check the voice clip is clean and its transcript is correct. Try **Recording** with **Generate** to test it quickly. |
| **A line is cut off** | The shot is too short for the line. Lengthen the shot or shorten the line. |
| **Final video is "Incomplete"** | One or more shots aren't rendered. The message names them. |
| **A shot says "Changed"** | You've edited it since rendering. Render it again, or **Keep this take** if you know it's fine. |
| **/refine says the review was unreadable** | Pick an AD model that can look at pictures. |
| **"macOS is blocking Storyboard" from the archive folder** | macOS checks the app you started Storyboard from, not Storyboard itself. With `start.sh` in Terminal, that's **Terminal**: adding Python to the list does nothing. In System Settings → Privacy & Security → **Full Disk Access**, turn on **Terminal** (or, to allow less, turn on just **Removable Volumes** for Terminal under **Files & Folders**). **Open the macOS setting** in **⚙ Settings → General → Archive** takes you there. Quit Terminal (⌘Q) and open it again, then run `./start.sh --restart --lan`. If it stops working later, check Terminal is still on. Don't start Storyboard with `sudo`: macOS checks it the same way, and everything it writes would then belong to root. |
| **Swap climbs and turns red** | The shot needs more memory than your Mac has. Stop, shorten the shot or lower the frame size, and try again. |

Still stuck? Open an issue on [GitHub](https://github.com/crashtestoz/storyboard/issues) and say what you did and what you saw. Copy the **Clip summary for sharing** from the shot's **Details** panel, which is made for exactly this.

---

## 16. Glossary

| Word | Meaning |
| --- | --- |
| **Shot** | One continuous clip. A storyboard is a list of shots. |
| **Scene description** | Text that's true of every shot. |
| **Prompt** | The words that tell the model what to make. |
| **Render** | To make the video from your words and pictures. |
| **Draft** | A fast, rough render for checking an idea. |
| **Cast** | The characters you've set up for the project. |
| **Reference image** | A picture the model uses as a guide. |
| **Floating picture-in-picture box** | A presenter filmed on green, shown in a rounded box over another video. |
| **Chain** | Starting a shot from where the previous shot ended. |
| **Seed** | The number behind the random choices. Same seed and words, same result. |
| **Steps** | How hard the model works on each clip. More is better and slower. |
| **Storyboard AD** | The chat assistant that reviews and edits your board. |
| **/refine** | An automatic loop that renders a draft, checks it against a list and improves the prompt. |
| **Assemble** | Joining the finished shots into one video. |
