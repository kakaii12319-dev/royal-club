# Royal Club — MVP social

Plataforma de entretenimento social com créditos exclusivamente fictícios, sem depósitos, saques, transferências, conversão em dinheiro ou prêmios de valor real.

## Requisitos
Python 3.10+

## Instalação
```bash
python -m venv .venv
source .venv/bin/activate  # Windows: .venv\\Scripts\\activate
pip install -r requirements.txt
```

Configure variáveis de ambiente antes de iniciar:
```bash
export APP_SECRET="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')"
export ADMIN_USERNAME="admin"
export ADMIN_PASSWORD="troque-por-uma-senha-forte-com-12-ou-mais"
export COOKIE_SECURE="0"  # use 1 em HTTPS
uvicorn main:app --host 0.0.0.0 --port 8000
```
Windows PowerShell:
```powershell
$env:APP_SECRET = python -c "import secrets; print(secrets.token_urlsafe(48))"
$env:ADMIN_USERNAME = "admin"
$env:ADMIN_PASSWORD = "troque-por-uma-senha-forte-com-12-ou-mais"
$env:COOKIE_SECURE = "0"
uvicorn main:app --reload
```
Abra http://127.0.0.1:8000

## Observações
- O administrador é criado automaticamente na primeira inicialização.
- O banco SQLite é criado em `royal_club.db`.
- Em hospedagem, use volume persistente e `COOKIE_SECURE=1` quando houver HTTPS.
- Este MVP não implementa recuperação de senha, verificação de e-mail, proteção anti-bot, rate limiting, CSRF tokens dedicados ou monitoramento. Antes de abrir ao público, essas camadas e revisão de segurança são obrigatórias.
- Blackjack é uma rodada simplificada automática, não uma mesa interativa completa.
- Resultados são gerados no servidor; créditos não têm valor monetário.
