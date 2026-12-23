from django import template
from ..logfiles import diagnostic

register=template.Library()
register.filter('safe_diagnostic',diagnostic)



@register.filter
def audio_name(value):
    """Use just the filename in short control labels."""
    return str(value or '').replace('\\', '/').rstrip('/').rsplit('/', 1)[-1]
