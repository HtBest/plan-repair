"""Preserve the patch candidate count on providers with single-output requests."""
import os


def patch_responses(client, **kwargs):
    count = kwargs.pop('n', 1)
    default = '1' if os.environ.get('CLEANAI_API_KEY') else '5'
    maximum = int(os.environ.get('FORMAL_SPEC_MAX_COMPLETIONS_PER_REQUEST', default))
    if type(count) is not int or count < 1 or not 1 <= maximum <= 8:
        raise ValueError('Invalid completion count/provider capability')
    remaining = count
    while remaining:
        batch = min(maximum, remaining)
        yield client.chat.completions.create(n=batch, **kwargs)
        remaining -= batch
