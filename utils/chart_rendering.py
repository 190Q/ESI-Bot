"""Render Discord charts without blocking the event loop."""

import asyncio
from threading import Lock

from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure


_render_lock = Lock()


def _render(renderer, args):
    # Matplotlib has shared internals even when each render owns its figure.
    with _render_lock:
        return renderer(*args)


async def render_chart(renderer, *args):
    return await asyncio.to_thread(_render, renderer, args)


def dark_chart():
    figure = Figure(figsize=(12, 6), facecolor="#2b2d31")
    FigureCanvasAgg(figure)
    axes = figure.subplots()
    axes.set_facecolor("#2b2d31")
    for spine in axes.spines.values():
        spine.set_color("white")
    return figure, axes
