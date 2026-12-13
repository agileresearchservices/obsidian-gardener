"""Settings are in pyproject.toml. This only makes every build start clean: setuptools keeps `build/lib` between builds, so a file
deleted from the source would still be installed by the next `pipx install` from the same folder."""
import shutil

from setuptools import setup
from setuptools.command.build_py import build_py


class CleanBuild(build_py):
    def run(self):
        shutil.rmtree(self.build_lib, ignore_errors=True)
        super().run()


setup(cmdclass={"build_py": CleanBuild})
