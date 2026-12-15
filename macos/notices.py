"""Collect redistribution notices from the Homebrew Python build environment."""
from importlib.metadata import distributions
from pathlib import Path
import sys

out = Path(sys.argv[1])
brew = Path('/opt/homebrew/opt')
with out.open('wb') as stream:
    def add(name, file):
        stream.write(('\n\n---- '+name+' ----\n').encode())
        data = file.read_bytes()
        if b'\x00' in data:
            raise ValueError(f'Binary in notices: {file.name}')
        stream.write(data)
    for package in sorted(distributions(),key=lambda p:p.name):
        if package.name == 'pip':
            continue
        for file in package.files or []:
            if file.name.lower().startswith(('license','copying','notice')) or '.dist-info/licenses/' in str(file):
                add(package.name,Path(package.locate_file(file)))
    if sys.platform == 'win32':
        add('Python', Path(sys.base_prefix)/'LICENSE.txt')
    for relative in ['python@3.14/LICENSE','openssl@3/LICENSE.txt','zstd/LICENSE','mpdecimal/COPYRIGHT.txt','xz/COPYING','xz/COPYING.0BSD']:
        file = brew/relative
        if file.exists():
            add(relative,file)
