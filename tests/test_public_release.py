from scripts.check_public_release import scan
from scripts import setup_discord


def test_rejects_private_files_and_tokens_without_printing_values(tmp_path):
    (tmp_path / 'data').mkdir()
    (tmp_path / 'data/.gitkeep').touch()
    (tmp_path / '.env.example').write_text('API_KEY=\n')
    assert scan(tmp_path) == []
    (tmp_path / '.env').write_text('private setting')
    (tmp_path / 'data/account.json').write_text('{}')
    (tmp_path / 'source.py').write_text('value = "' + 'sk-' + 'a' * 32 + '"')
    assert set(scan(tmp_path)) == {('.env','private_or_generated_file'),
        ('data/account.json','private_or_generated_file'), ('source.py','api_token')}


def test_setup_requires_own_application_before_prompting(monkeypatch):
    monkeypatch.setattr(setup_discord, 'APPLICATION_ID', '')
    monkeypatch.setattr(setup_discord.getpass, 'getpass', lambda *a: (_ for _ in ()).throw(AssertionError('no prompt')))
    assert setup_discord.main() == 1
