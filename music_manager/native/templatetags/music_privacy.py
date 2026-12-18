from django import template
from ..logfiles import diagnostic

register=template.Library()
register.filter('safe_diagnostic',diagnostic)
