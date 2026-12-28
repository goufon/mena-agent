# Подключение `mena-agent` к Hermes Agent (Этап 3 — Shadow Mode)

Этот каталог содержит всё нужное, чтобы запустить Hermes Agent поверх нашего проверенного read-only ядра `mena-agent` в режиме бумажной торговли (Shadow Mode — реальный TON mainnet, **0 реальных трат**).

## Что подключается по MCP

Команда `python -m mena_agent.mcp` поднимает локальный MCP-сервер (JSON-RPC 2.0 по stdio) без внешних зависимостей:

- **8 read-only TON-инструментов:** `ton_nft_history`, `ton_wallets`, `ton_trader_profile`, `ton_gift_search`, `ton_jetton`, `ton_check_offer`, `ton_portfolio`, `ton_market_search`.
- **6 локальных инструментов бумажного журнала (SQLite `.cache/paper_journal.sqlite`):** `paper_record_decision`, `paper_close_position`, `paper_portfolio_report`, `paper_list_decisions`, `paper_add_lesson`, `paper_get_lessons`.
- Если передать флаг `--readonly-only`, сервер отдаст строго 8 read-only TON-тулзов без журнала.
- Никаких приватных ключей, подписи транзакций и отправки в блокчейн на Этапе 3 нет.

## Быстрая настройка

1. Проверьте, что в корне `mena-agent/` лежит `.env` с `TONCENTER_API_KEY` и обновлена локальная база подарков (`.cache/gifts.sqlite`).
2. Добавьте блок `mcp_servers:` из [config.example.yaml](config.example.yaml) в `~/.hermes/config.yaml` (подставив ваш абсолютный путь к `mena-agent/.venv/bin/python`).
3. Подключите торговые скиллы в Hermes (симлинком, чтобы правки сразу подхватывались):

```bash
# Запускайте из корня репозитория mena-agent
mkdir -p ~/.hermes/skills/ton-trading
ln -sfn "$PWD/hermes/skills/ton-trading/ton-offer-safety" ~/.hermes/skills/ton-trading/ton-offer-safety
ln -sfn "$PWD/hermes/skills/ton-trading/ton-gift-hunter" ~/.hermes/skills/ton-trading/ton-gift-hunter
ln -sfn "$PWD/hermes/skills/ton-trading/ton-paper-trader" ~/.hermes/skills/ton-trading/ton-paper-trader
```

4. Запустите Hermes и вызовите `/ton-paper-trader` — агент загрузит уроки `L2`, проверит виртуальный банк (`500 GRAM` по умолчанию), просканирует живой TON mainnet, проверит кандидатов через `ton_check_offer` и запишет бумажные сделки в `.cache/paper_journal.sqlite`.

## Проверка MCP-сервера без Hermes

```bash
printf '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"smoke","version":"1"}}}\n{"jsonrpc":"2.0","id":2,"method":"tools/list"}\n' \
  | .venv/bin/python -m mena_agent.mcp
```
