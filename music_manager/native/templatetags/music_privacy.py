from django import template
from ..logfiles import diagnostic

register=template.Library()
register.filter('safe_diagnostic',diagnostic)


@register.simple_tag
def shared_witnesses(group):
    from ..diagnostics import witness_report
    if not isinstance(group, dict):
        return witness_report({}, {})
    proof = group.get('acoustic_comparison')
    saved = group.get('shared_checks')
    return witness_report(proof if isinstance(proof, dict) else {},
                          saved if isinstance(saved, dict) else {})


@register.filter
def audio_name(value):
    """Use just the filename in short control labels."""
    return str(value or '').replace('\\', '/').rstrip('/').rsplit('/', 1)[-1]
