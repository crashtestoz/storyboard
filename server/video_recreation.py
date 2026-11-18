"""Project-wide opt-in for the reference-video recreation workflow."""
def repair_imported_timing(shot):
    """Repair the original importer's frame-valued padding trim, once.

    Normal storyboard trims have always been seconds. Only migrate a trim
    that exactly matches the padding recorded by the old video importer;
    keep manually edited trims and all ordinary shots unchanged.
    """
    source = shot.get('sourceVideo') or {}
    if not source.get('importId') or source.get('timingVersion', 0) >= 2:
        return False
    try:
        padding = int(source.get('referencePaddedToFrames', shot['frames'])) - (int(source['endFrame']) - int(source['startFrame']))
        changed = padding > 0 and shot.get('trimOut') == padding and not shot.get('trimIn')
        if changed:
            shot['trimOut'] = padding / 24
        source['timingVersion'] = 2
        return changed
    except (KeyError, ValueError, TypeError):
        return False


def enabled(board):
    value = board.get("videoRecreation")
    if isinstance(value, bool):
        return value
    # Older projects with attached/imported video keep their existing workflow.
    return any(s.get("referenceVideos") or s.get("sourceVideo") for s in board.get("shots", []))


def effective_shot(shot, board):
    if enabled(board):
        return shot
    return {**shot, "referenceVideos": [], "followReferenceSinging": False,
            "castIdentityParts": None, "castIdentityScope": "full", "recreationAdapter": "", 'recreationMasked':False}
