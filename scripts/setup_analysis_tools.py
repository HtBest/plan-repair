"""Install pinned analysis binaries under project/tmp; never request model APIs."""
import argparse
import hashlib
import json
from pathlib import Path
import platform
import shutil
import subprocess
import tarfile
import urllib.request
import zipfile

REPO=Path(__file__).resolve().parents[1]
TOOLS=REPO.parent/'tmp/tools'


def download(url,path,digest=None):
    if not path.exists():
        staging=path.with_suffix(path.suffix+'.partial')
        with urllib.request.urlopen(url,timeout=60) as src,staging.open('wb') as dst:shutil.copyfileobj(src,dst)
        staging.replace(path)
    h=hashlib.file_digest(path.open('rb'),'sha256').hexdigest()
    if digest and h!=digest.removeprefix('sha256:'):raise ValueError('Checksum mismatch for '+str(path))
    return h


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--joern',action='store_true');a=parser.parse_args()
    TOOLS.mkdir(parents=True,exist_ok=True);records={}
    if platform.system()=='Darwin':
        helper=TOOLS/'greadlink'
        if not helper.exists():
            helper.write_text('#!/usr/bin/env python3\nimport os,sys\nprint(os.path.realpath(sys.argv[-1]))\n');helper.chmod(0o755)
    urls={
        'maven.tar.gz':'https://archive.apache.org/dist/maven/maven-3/3.9.11/binaries/apache-maven-3.9.11-bin.tar.gz',
        'jacoco-agent.jar':'https://repo.maven.apache.org/maven2/org/jacoco/org.jacoco.agent/0.8.13/org.jacoco.agent-0.8.13-runtime.jar',
        'jacoco-cli.jar':'https://repo.maven.apache.org/maven2/org/jacoco/org.jacoco.cli/0.8.13/org.jacoco.cli-0.8.13-nodeps.jar'}
    for name,url in urls.items():records[name]={'url':url,'sha256':download(url,TOOLS/name)}
    if not (TOOLS/'maven').exists():
        with tarfile.open(TOOLS/'maven.tar.gz') as archive:archive.extractall(TOOLS,filter='data')
        (TOOLS/'apache-maven-3.9.11').rename(TOOLS/'maven')
    machine='arm64' if platform.machine() in ('arm64','aarch64') else 'x86_64'
    operating=platform.system()
    release=json.loads(urllib.request.urlopen('https://api.github.com/repos/OpenJML/OpenJML/releases/tags/21.0.28',timeout=60).read())
    asset_name=('openjml-macos-'+machine if operating=='Darwin' else ('openjml-ubuntu-arm64' if machine=='arm64' else 'openjml-ubuntu-24.04'))+'-21.0.28.zip'
    asset=next(x for x in release['assets'] if x['name']==asset_name)
    records['openjml.zip']={'url':asset['browser_download_url'],'sha256':download(asset['browser_download_url'],TOOLS/'openjml.zip',asset.get('digest'))}
    if not (TOOLS/'openjml').exists():
        with zipfile.ZipFile(TOOLS/'openjml.zip') as archive:archive.extractall(TOOLS/'openjml')
        for file in (TOOLS/'openjml').rglob('*'):
            if file.is_file() and file.suffix in ('','.sh'):file.chmod(file.stat().st_mode|0o111)
    if a.joern:
        joern_os='macos' if operating=='Darwin' else 'linux'
        name='joern-cli-'+joern_os+'-'+machine+'.zip'
        url='https://github.com/joernio/joern/releases/download/v4.0.651/'+name
        records['joern-cli.zip']={'url':url,'sha256':download(url,TOOLS/'joern-cli.zip')}
        if not (TOOLS/'joern').exists():
            with zipfile.ZipFile(TOOLS/'joern-cli.zip') as archive:archive.extractall(TOOLS/'joern')
            for file in (TOOLS/'joern/joern-cli').rglob('*'):
                if file.is_file() and file.suffix in ('','.sh'):file.chmod(file.stat().st_mode|0o111)
    (TOOLS/'installed-downloads.json').write_text(json.dumps(records,indent=2)+'\n')
    print(json.dumps({'installed':list(records),'directory':str(TOOLS)}))


if __name__=='__main__':main()
