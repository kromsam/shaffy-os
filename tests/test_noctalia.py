"""Keys that Noctalia's runtime files override are reported."""

from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import support  # noqa: F401
from shaffy.noctalia import overlaps


class OverlapTests(unittest.TestCase):
    def test_keys_set_by_fragments_and_runtime_files_are_reported(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            rendered = root / 'rendered'
            rendered.mkdir()
            (rendered / '90-base.toml').write_text('[theme]\nmode = "light"\n[bar]\nposition = "top"\n')
            (rendered / '97-supplement.toml').write_text('[bar]\nposition = "bottom"\n')
            home = root / 'home'
            (home / '.config/noctalia').mkdir(parents=True)
            (home / '.local/state/noctalia').mkdir(parents=True)
            (home / '.config/noctalia/99-runtime.toml').write_text('[bar]\nposition = "bottom"\n')
            (home / '.local/state/noctalia/settings.toml').write_text('[theme]\nmode = "dark"\n[unrelated]\nkey = 1\n')
            found = {
                (key, source.split('/')[-1]): (managed, runtime)
                for key, managed, source, runtime in overlaps(rendered, home)
            }
            self.assertEqual(
                found,
                {
                    ('bar.position', '99-runtime.toml'): ('bottom', 'bottom'),
                    ('theme.mode', 'settings.toml'): ('light', 'dark'),
                },
            )

    def test_the_toggles_own_their_keys_in_the_runtime_file(self):
        with tempfile.TemporaryDirectory() as directory:
            rendered, home = Path(directory) / 'rendered', Path(directory) / 'home'
            rendered.mkdir()
            (rendered / '90-shell.toml').write_text('[widget.clock]\nformat = "a"\n[bar]\nposition = "top"\n')
            (home / '.config/noctalia').mkdir(parents=True)
            (home / '.config/noctalia/99-runtime.toml').write_text(
                '[widget.clock]\nformat = "b"\n[bar]\nposition = "top"\n'
            )
            self.assertEqual([key for key, *_ in overlaps(rendered, home)], ['bar.position'])

    def test_missing_runtime_files_mean_no_overlaps(self):
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / '90-base.toml').write_text('[theme]\nmode = "light"\n')
            self.assertEqual(overlaps(directory, directory), [])


if __name__ == '__main__':
    unittest.main()
