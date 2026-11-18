"""Appearance attributes selected from Cast rather than a reference performer."""
PARTS = ('face', 'hair', 'head', 'body', 'clothing', 'jewellery', 'makeup')
HEAD_PARTS = ('face', 'hair', 'head')
LABELS = {'face':'face', 'hair':'hair', 'head':'head shape', 'body':'body shape and proportions',
          'clothing':'clothing and headwear', 'jewellery':'jewellery', 'makeup':'makeup'}


def selected_parts(shot):
    value = shot.get('castIdentityParts')
    if isinstance(value, list):
        return [part for part in PARTS if part in value]
    return list(HEAD_PARTS if shot.get('castIdentityScope') == 'head' else PARTS)


def describe(parts):
    labels = [LABELS[part] for part in parts]
    if len(labels) < 2:
        return ''.join(labels)
    return ', '.join(labels[:-1]) + ' and ' + labels[-1]


def selection_instruction(shot):
    """Explicit checkbox choices take precedence over broad appearance prose."""
    parts = selected_parts(shot)
    remaining = [part for part in PARTS if part not in parts]
    text = 'Cast appearance selection priority: '
    if parts:
        text += f'Use Cast portraits for {describe(parts)}. '
    else:
        text += 'Use the original reference performers for all appearance attributes. '
    if remaining and parts:
        text += f'Use the corresponding reference performers for {describe(remaining)}. '
    return text + ('Treat makeup separately from facial features, and jewellery separately from clothing. '
                   'Movement, expression, framing and setting follow the reference and shot directions. '
                   'These appearance selections take priority over broader body, costume or identity statements elsewhere in the prompt.')
