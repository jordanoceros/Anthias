"""Validate and encrypt a recovery tar, or decrypt it offline with the retained RSA key."""
import hashlib
import json
import os
import sqlite3
import sys
import tarfile
import tempfile
from pathlib import Path
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

oaep = padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None)


def seal(file, expected):
    media = {}
    with tarfile.open(file, 'r:') as tar, tempfile.TemporaryDirectory() as td:
        db = Path(td) / 'playlist.db'
        for member in tar:
            if not member.isfile():
                continue
            stream = tar.extractfile(member)
            if member.name == '.anthias/anthias.db':
                db.write_bytes(stream.read())
            if member.name.startswith('anthias_assets/'):
                media[member.name] = hashlib.file_digest(stream, 'sha256').hexdigest()
        assert tar.getmember('.anthias/anthias.conf').size and db.exists()
        con = sqlite3.connect(db)
        assert con.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
        assert con.execute('SELECT count(*) FROM assets').fetchone()[0] == expected['count']
        con.close()
    assert hashlib.sha256(json.dumps(media, sort_keys=True).encode()).hexdigest() == expected['media']
    public = serialization.load_pem_public_key(Path(__file__).with_name('recovery.pem').read_bytes())
    key, nonce = os.urandom(32), os.urandom(12)
    ciphertext = AESGCM(key).encrypt(nonce, file.read_bytes(), None)
    Path(str(file) + '.encrypted').write_bytes(public.encrypt(key, oaep) + nonce + ciphertext)
    file.unlink()


if __name__ == '__main__':
    mode, source, arg = sys.argv[1:]
    if mode == 'restore':
        private = serialization.load_pem_private_key(Path(arg).read_bytes(), password=None)
        data = Path(source).read_bytes()
        key = private.decrypt(data[:384], oaep)
        plain = AESGCM(key).decrypt(data[384:396], data[396:], None)
        with open(source + '.tar', 'xb') as out:
            out.write(plain)
    elif mode == 'seal':
        seal(Path(source), json.loads(arg))
    else:
        raise ValueError(mode)
