from django import template

register = template.Library()

@register.filter
def get_item(d, key):
    if not isinstance(d, dict):
        return 0
    return d.get(key, 0)

@register.filter
def replace_underscore(value):
    if isinstance(value, str):
        return value.replace("_", " ")
    return value

@register.filter
def in_list(value, lst):
    return value in (lst or [])