"""Fixed program identities. Never configured by checkout or update requests."""
from dataclasses import dataclass
from pathlib import Path


SOURCE_REPOSITORY = 'venomenon328/picross'
SOURCE_REPOSITORY_ID = 1381196633


@dataclass(frozen=True)
class Distribution:
    repository: str
    repository_id: int
    anchor: str

    def binding(self):
        return {'repository': self.repository, 'repository_id': self.repository_id, 'anchor': self.anchor}


@dataclass(frozen=True)
class Product:
    key: str
    title: str
    executable: str
    install_directory: str
    state_directory: str
    anchor: str
    directory: str
    msi_title: str
    icon_resource: str
    distribution: Distribution | None = None

    @property
    def package(self): return 'tools/' + self.directory
    @property
    def source(self): return Path(__file__).resolve().parents[1] / self.package
    @property
    def registry(self): return 'Software\\' + self.state_directory
    @property
    def marker(self): return 'Global\\' + self.state_directory + '.Running.'
    @property
    def environment(self): return self.key + '-app-release'
    @property
    def prefix(self): return self.key + '-v'
    @property
    def provenance(self): return 'picross-' + self.key + '-release-v1'
    @property
    def signed(self): return 'picross-' + self.key + '-release-v2'
    @property
    def distribution_provenance(self): return 'picross-' + self.key + '-release-v3'
    @property
    def distribution_signed(self): return 'picross-' + self.key + '-release-v4'
    @property
    def signature(self): return 'picross-' + self.key + '-signature-v1'
    @property
    def trust(self): return 'picross-' + self.key + '-trust-v1'
    @property
    def line(self): return tuple(map(int, self.anchor.split('.')[:2]))

PW = Product('pw', 'Picross-Produktionsassistent', 'Picross-Start', 'Picross-Produktionsassistent', 'PicrossProductionWorkspace', '0.1.0',
             'production_workspace', 'Picross-Produktionsassistent', 'assets/launcher.ico',
             Distribution('venomenon328/picross-pw', 1482489022, '20d14e217ac8b95c26eacb3610ca66ddabe0b948'))
PE = Product('pe', 'Picross-Bestandseditor', 'Picross-Bestandseditor', 'PicrossPuzzleEditor', 'PicrossPuzzleEditor', '0.2.0',
             'puzzle_editor', 'Picross-Bestandseditor', 'assets/editor.ico',
             Distribution('venomenon328/picross-pe', 1482489689, '734afb36050f4893f4dcb70aea8feedb5f86a3d6'))
PG = Product('pg', 'Picross', 'Picross-Game', 'PicrossGame', 'PicrossGame', '0.1.0',
             'game_app', 'Picross-Spiel', 'assets/game.ico')
PRODUCTS = (PW, PE, PG)
