"""A deterministic local renderer for composable cartoon scenes."""

from . import animals, settings
from .paper import Paper
from .scene import Scene


class Illustrator:
    identity = "postcard-v1"

    def draw(self, scene: Scene):
        g = Paper(scene.palette)
        settings.backdrop(g, scene.scene)
        animals.face(g, scene.animal, scene.pose)
        settings.foreground(g, scene.scene)
        animals.paws(g, scene.animal, scene.pose, desk=scene.scene in ("coffee", "laptop"))
        settings.ornament(g, scene.motif, scene.pose)
        g.heading(scene.top)
        g.heading(scene.bottom, bottom=True)
        return g.raster()
