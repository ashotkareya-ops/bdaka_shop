# coding: utf-8
"""BDAKA SHOP. Устанавливается командой python update_stars.py рядом с main.py.

Остановите локального бота. Никакие ключи, токены или параметры базы для установки не нужны.
Обновление добавляет выключенный по умолчанию режим выбора количества перед @username.
Бот сам добавит в products поле activation_quantity при очередном запуске init_db.
В /admin выберите свой товар без поставщика, «Выдача и текст для покупателя»,
«Количество звёзд → @username», режим ручной выдачи, текст и «Сохранить».
При создании товара цену указывайте за 1000, например 1352. Общая сумма округляется
вверх до рубля. Для проверки можно использовать отдельную скрытую тестовую установку.
Проверьте актуальные условия Telegram, прежде чем принимать платежи за цифровые товары.
"""
from pathlib import Path
import os
import sys
import tempfile
import hashlib
import shutil
import subprocess


def project_dir():
    for root in [Path.cwd().resolve(), Path(__file__).resolve().parent]:
        if (root / "main.py").is_file() and (root / "bot" / "loader.py").is_file():
            return root
    raise SystemExit("Помести update_stars.py в папку с main.py и повтори команду.")


def fingerprint(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def replace_file(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, prefix="stars-", suffix=".tmp") as tmp:
        tmp.write(data)
        name = Path(tmp.name)
    try:
        shutil.copymode(path, name)
        os.replace(name, path)
    finally:
        name.unlink(missing_ok=True)


def verify(root):
    # Изолированная проверка загрузки обработчиков, без polling и обращений к рабочей БД.
    program = """
from bot.loader import create_dispatcher
from bot.handlers.activation import Recipient, pick_count, enter_count
from database.models.product import Product
from services.activations import PACKS, pack_total
dp = create_dispatcher()
assert hasattr(Product, "activation_quantity")
assert [pack_total(1352, n) for n in PACKS] == [68, 136, 338, 676, 1352]
"""
    env = dict(os.environ, BOT_TOKEN="123456:CHECK_ONLY", ADMIN_IDS="1",
               DATABASE_URL="sqlite+aiosqlite:///:memory:", PYTHONIOENCODING="utf-8")
    proc = subprocess.run([sys.executable, "-B", "-c", program], cwd=root, env=env,
                          capture_output=True, timeout=60)
    if proc.returncode:
        diagnostic = proc.stderr.decode("utf-8", errors="replace").strip().splitlines()
        if diagnostic and diagnostic[-1].startswith(("ModuleNotFoundError:", "ImportError:")):
            print(diagnostic[-1][:200])
        raise RuntimeError("Не загрузились модули. Проверь активное окружение и зависимости.")


def main():
    root = project_dir()
    print("Проект", root)
    todo = []
    errors = []
    for name, edits in PATCH.items():
        p = root / name
        if not p.is_file() or p.is_symlink() or not p.resolve().is_relative_to(root):
            errors.append(name)
            continue
        data = p.read_bytes()
        s = data.decode("utf-8-sig").replace("\r\n", "\n")
        digest = fingerprint(s)
        if digest in VERSIONS[name].values():
            continue
        if digest not in VERSIONS[name]:
            errors.append(name)
            continue
        for before, after, count in edits:
            if s.count(before) != count:
                raise SystemExit("Не совпала структура файла " + name)
            s = s.replace(before, after)
        if fingerprint(s) != VERSIONS[name][digest]:
            raise SystemExit("Не удалось проверить новый файл " + name)
        compile(s, name, "exec")
        if b"\r\n" in data:
            s = s.replace("\n", "\r\n")
        todo.append((p, data, s.encode("utf-8-sig" if data.startswith(b"\xef\xbb\xbf") else "utf-8")))
    if errors:
        print("Обнаружена другая версия или отсутствуют файлы:")
        print(*errors, sep="\n")
        raise SystemExit("Установка остановлена до записи. Сохрани этот список для сверки.")
    if not todo:
        print("Обновление уже установлено.")
        return
    backup = Path(tempfile.mkdtemp(prefix="bdaka-before-stars-", dir=root.parent))
    print("Копия исходных файлов", backup)
    for p, old, new in todo:
        saved = backup / p.relative_to(root)
        saved.parent.mkdir(parents=True, exist_ok=True)
        saved.write_bytes(old)
    written = []
    try:
        for p, old, new in todo:
            if p.read_bytes() != old:
                raise RuntimeError("Файл изменился во время установки " + str(p))
            replace_file(p, new)
            written.append((p,old))
            print("Обновлён", p.relative_to(root))
        verify(root)
    except (Exception, KeyboardInterrupt) as error:
        for p, old in reversed(written):
            replace_file(p, old)
        raise SystemExit("Установка отменена, исходные файлы восстановлены. " + str(error))
    print("ГОТОВО. Проверка пройдена. При следующем запуске бот добавит поле в БД.")
    print("Выложи обновлённые папки bot, services и database вместе и перезапусти бота.")
    print("В /admin укажи цену за 1000 звёзд и включи «Количество звёзд → @username» для нужного товара.")


VERSIONS = {
    "database/models/product.py": {
        "90d14293a56cfd6bd38a53e3f63815b671526ad4fe46db92d96c5b41667bca87": "71cd055187c093c2acdf3a96d49a2efaec0baf3f0282cb46c77082a019562c4c"
    },
    "database/engine.py": {
        "3a6f0b5fa7677571a411d9d4b5b02cc1e3d6c341ab1975eedf4cece29bd0aa2e": "fb9ec03b56bd9ec87c45b2797b999256b37ce6dbd01f4879378c242fdfae8474",
        "f3eb45cf55d81bd62c3fad965eedcc3cd3e2b82f7e726f3eadfb23829aef4ed6": "86e4bb9fd4d55607e1e7139cada5ad67bbaace135fddad3e4040e5fc02ce39f5",
        "c4efe115bebbdfe6613eedac421cbc7e18bb99c612469f3c40303929c09d359d": "482281d78ce59679c88269556c50e350ad8f12f17e7814db03dca70e3197f1f6"
    },
    "bot/middlewares/wizards.py": {
        "03055c444dd58270a3a4866fb5ec2852b8d614e954c5ea5b3a3d551d08217caa": "50be5f4ed92f6afc6373b65a3e017d9d4fbdb4d32c4a21aa70adb52f42b79ae1",
        "bcb5bd573e783d53ee1df5e60aa07a63f8a96b0880b33ce2c33ef1b439a3690b": "3807607a2be9c2420de73795b9e6b4d580a5ffd8093de4e7d58f983f25b8548d",
        "53a99feacbe22f50e14e52400f2789d15eaef344ce9ed11cecb7d9d3d24c7355": "5bc84997a7e81c0f7b0c02e52e9e5b79ce9a9bb07b2ff1d090ab05ef076e3ccc"
    },
    "services/activations.py": {
        "daae1c1b82339e62048e6d548b48c8eee0a4497d503b3093f158463ab9f111c3": "2ec838fd731e970f438bef3e718226f79f17afa24ff0da4a71cd6b79565cdff6"
    },
    "bot/keyboards/products.py": {
        "5b9270ff9708d782aeb615eef10dc96d4c295b0a9aac1477aaa9f562b2a38d00": "91255320199fe2176bcdb08e15cd7b3e63e6e0b4e4ab0b22492005f6e82a0476"
    },
    "bot/handlers/catalog.py": {
        "8f07bc312d4d469d85b5175b36666eaf358fb1de2c05b3c2d4021936f082dc78": "d379b4031da218860a59f093f3ae4d61a68f76b8d89f2e69fd74d6df0e3a075f"
    },
    "bot/handlers/activation.py": {
        "873f6729a132e59276ee858c742f54adc1100b26ff90f8e9a4c703f7930c4c6a": "4a9528251548ae751d0d0818f71e956117e622d3d0d1f9637533bc13d31e505f"
    },
    "bot/handlers/orders.py": {
        "d1648473e11c881f2c0d28e3ee18890ae0e03a85794dcaaa42c1f9c68f0ba2a8": "3a60207406ea65697d42b0b76903d86a815dd3db4c3c3ceaf6fae48cf9c3e1f8",
        "ec79398112dfb0e6d683894327cf2697fdac2b4af7cf3a9bf5bb501edef727e3": "228c97cdb5b3a6369bf0eebfda2910fc95ad736ce8ec874d3d8121df6f80330c"
    },
    "bot/handlers/admin/activations.py": {
        "cc5d0f38a93ca082363e22240557ee5863bc6741737aec5b11be20ce440f387b": "df4b0410ca17f2a8e2f73ed78fcfc2aa65b5f893f89fa35224892a6fff05eb4b"
    },
    "bot/handlers/purchases.py": {
        "c178659b02d95c4cf46c4b29264b948403d06b59f198f1824760fd27e13a272f": "db5430bdf59c431a96e7515edcd7f84cadedaebdd35c7e40317eac2c3570042f",
        "d5742d03c8bff7a06e406242948a8d1d973b25d4dbf2324155b3de8de856b2f9": "39e713dc62b41eef5d1f96e004c4630282ef8f360950e07ec3c22eac4e01073e"
    },
    "bot/handlers/admin/dashboard.py": {
        "08c577182993d88c9fc3d091f1648c09cc061992cc94753a7228000e6a41a16a": "6f004a80649df2b54de801b0c2a6f1ff847263bf608b0e66fe372418c1e51cd7",
        "359efa7f3d88213282eefed5db9a152a55bae5b4627522c540702679514d39a7": "9c993cc60dbfabe6a0a87db2b94eaef1a9154e461b3411095ff6549c75d573c0",
        "3959dd23ea06a4a48c7de4b2c97bd9685d32bc3f2c778f665a31113f4c1da3c9": "1d47b98a8deb33a73c44550eeaa6f7655cdce734b2b7d82056eec26992287a06"
    },
    "bot/handlers/admin/products.py": {
        "53923858535aceb3db730ae250224cb0d4928a467bcd75f0a68e57a7dfaf2de2": "b09271ed41405dca132d68e2a91b07200cc9f2694a186894b52de0c1eeee7341"
    }
}

PATCH = {
    'database/models/product.py': [
        (
            (
                '    activation_stars_only: Mapped'
            ),
            (
                '    # Optional preset/custom amount before the recipient. Price is per 1000 in this mode.\n'
                '    activation_quantity: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())\n'
                '    activation_stars_only: Mapped'
            ),
            1,
        ),
    ],
    'database/engine.py': [
        (
            (
                '        ("activation_stars_only",'
            ),
            (
                '        ("activation_quantity", "BOOLEAN NOT NULL DEFAULT FALSE"),\n'
                '        ("activation_stars_only",'
            ),
            1,
        ),
    ],
    'bot/middlewares/wizards.py': [
        (
            (
                '("myname:", "actpay:", "legal:agreement")'
            ),
            (
                '("myname:", "actpay:", "starqty:", "legal:agreement")'
            ),
            1,
        ),
    ],
    'services/activations.py': [
        (
            (
                'import math'
            ),
            (
                'import math\n'
                'from decimal import Decimal, ROUND_CEILING'
            ),
            1,
        ),
        (
            (
                'RUB_PER_STAR = 0.95'
            ),
            (
                'RUB_PER_STAR = 0.95\n'
                'MIN_UNITS, MAX_UNITS = 50, 1_000_000\n'
                'PACKS = (50, 100, 250, 500, 1000)\n'
                'UNITS_PROMPT = "Пришлите @username получателя звёзд."'
            ),
            1,
        ),
        (
            (
                'def activation_price(product):\n'
                '    if product.activation_stars_only:\n'
                '        return f"{star_amount(product.price)} ⭐"\n'
                '    return f"{product.price:.2f} ₽"'
            ),
            (
                'def valid_quantity(product, quantity):\n'
                '    if type(quantity) is not int:\n'
                '        return False\n'
                '    return MIN_UNITS <= quantity <= MAX_UNITS if product.activation_quantity else quantity == 1\n'
                '\n'
                '\n'
                'def pack_total(rate, quantity):\n'
                '    """The rate is per 1,000 units. Round only the final quote upwards to a whole rouble."""\n'
                '    if type(quantity) is not int or not MIN_UNITS <= quantity <= MAX_UNITS:\n'
                '        raise ValueError("Invalid number of Stars")\n'
                '    return int((Decimal(str(rate)) * quantity / 1000).to_integral_value(rounding=ROUND_CEILING))\n'
                '\n'
                '\n'
                'def activation_total(product, quantity):\n'
                '    if not valid_quantity(product, quantity):\n'
                '        raise ValueError("Invalid quantity for this product")\n'
                '    return pack_total(product.price, quantity) if product.activation_quantity else product.price\n'
                '\n'
                '\n'
                'def activation_price(product, quantity=1):\n'
                '    total = activation_total(product, quantity)\n'
                '    if product.activation_stars_only:\n'
                '        return f"{star_amount(total)} ⭐"\n'
                '    return f"{total} ₽" if product.activation_quantity else f"{total:.2f} ₽"\n'
                '\n'
                '\n'
                'def quantity_line(order):\n'
                '    return f"Количество: <b>{order.quantity} ⭐</b>\\n" if (order.quantity or 1) > 1 else ""'
            ),
            1,
        ),
        (
            (
                'prompt=product.activation_prompt, stars=product.activation_stars_only)'
            ),
            (
                'prompt=product.activation_prompt, stars=product.activation_stars_only,\n'
                '                quantity_enabled=bool(product.activation_quantity))'
            ),
            1,
        ),
        (
            (
                '        f"🎁 Получатель:'
            ),
            (
                '        f"{quantity_line(order)}"\n'
                '        f"🎁 Получатель:'
            ),
            1,
        ),
        (
            (
                '    kb = InlineKeyboardBuilder()'
            ),
            (
                '    bulk = (order.quantity or 1) > 1\n'
                '    kb = InlineKeyboardBuilder()'
            ),
            1,
        ),
        (
            (
                '        text += "\\nВозьми заказ в работу перед активацией. Сверь получателя в Telegram."'
            ),
            (
                '        text += ("\\nВозьми заказ в работу. Перед отправкой сверь количество и получателя." if bulk\n'
                '                 else "\\nВозьми заказ в работу перед активацией. Сверь получателя в Telegram.")'
            ),
            1,
        ),
        (
            (
                '        text += "\\nПодписка уже активирована вручную? Бот только отметит заказ выполненным и сообщит покупателю."'
            ),
            (
                '        text += (f"\\nВы уже отправили {order.quantity} ⭐ получателю? Бот только подтвердит выдачу." if bulk\n'
                '                 else "\\nПодписка уже активирована вручную? Бот только отметит заказ выполненным и сообщит покупателю.")'
            ),
            1,
        ),
        (
            (
                'text="✅ Я активировал",'
            ),
            (
                'text="✅ Звёзды отправлены" if bulk else "✅ Я активировал",'
            ),
            1,
        ),
        (
            (
                'f"Получатель: <code>@{escape(order.recipient_username)}'
            ),
            (
                'f"{quantity_line(order)}Получатель: <code>@{escape(order.recipient_username)}'
            ),
            2,
        ),
        (
            (
                'Сообщим в этом чате, когда активация завершится.'
            ),
            (
                'Сообщим в этом чате о выполнении заказа.'
            ),
            1,
        ),
        (
            (
                '    return await _send(bot, telegram_id,'
            ),
            (
                '    if (order.quantity or 1) > 1:\n'
                '        return await _send(bot, telegram_id,\n'
                '                           f"✅ <b>Выдача подтверждена · заказ #{order.id}</b>\\n"\n'
                '                           f"{escape(order.activation_title or \'Telegram Stars\')}\\n{quantity_line(order)}"\n'
                '                           f"Получатель: <code>@{escape(order.recipient_username)}</code>\\n\\n"\n'
                '                           "Проверьте баланс звёзд у получателя. Вопросы по оплате — /paysupport.")\n'
                '    return await _send(bot, telegram_id,'
            ),
            1,
        ),
    ],
    'bot/keyboards/products.py': [
        (
            (
                '        if product.activation_prompt and product.activation_stars_only:'
            ),
            (
                '        if product.activation_prompt and product.activation_quantity:\n'
                '            from services.activations import activation_price, MIN_UNITS\n'
                '            kb.button(text=f"{product.name} · от {MIN_UNITS} ⭐ · от {activation_price(product, MIN_UNITS)}",\n'
                '                      callback_data=f"product:{product.id}")\n'
                '            continue\n'
                '        if product.activation_prompt and product.activation_stars_only:'
            ),
            1,
        ),
    ],
    'bot/handlers/catalog.py': [
        (
            (
                'from aiogram import Router, F'
            ),
            (
                'from aiogram import Router, F\n'
                'from aiogram.fsm.context import FSMContext'
            ),
            1,
        ),
        (
            (
                'async def category_products(callback: CallbackQuery, session):'
            ),
            (
                'async def category_products(callback: CallbackQuery, session, state: FSMContext):'
            ),
            1,
        ),
        (
            (
                '    text = "Выберите товар, чтобы узнать подробности и перейти к оформлению."'
            ),
            (
                '    if len(products) == 1 and products[0].activation_quantity and products[0].activation_prompt:\n'
                '        from bot.handlers.activation import begin\n'
                '        return await begin(callback, session, state, products[0], single=True)\n'
                '    text = "Выберите товар, чтобы узнать подробности и перейти к оформлению."'
            ),
            1,
        ),
    ],
    'bot/handlers/activation.py': [
        (
            (
                'import secrets'
            ),
            (
                'import secrets\n'
                'import re'
            ),
            1,
        ),
        (
            (
                'from services.activations import activation_price, available, snapshot, star_amount, username'
            ),
            (
                'from services.activations import (MIN_UNITS, MAX_UNITS, PACKS, activation_price, activation_total,\n'
                '                                  available, snapshot, star_amount, username, valid_quantity)'
            ),
            1,
        ),
        (
            (
                '    entering = State()'
            ),
            (
                '    packages = State()\n'
                '    custom = State()\n'
                '    entering = State()'
            ),
            1,
        ),
        (
            (
                'async def begin(callback: CallbackQuery, session, state: FSMContext, product):\n'
                '    if callback.message.chat.id != callback.from_user.id or not await available(session, product):\n'
                '        return await callback.answer("Откройте доступный товар в личном чате с ботом.", show_alert=True)\n'
                '    clear_pending_input(callback.from_user.id)\n'
                '    await state.clear()\n'
                '    token = secrets.token_hex(10)\n'
                '    await state.set_data({"owner": callback.from_user.id, "offer": snapshot(product), "token": token})\n'
                '    await state.set_state(Recipient.entering)\n'
                '    kb = InlineKeyboardBuilder()\n'
                '    if username(callback.from_user.username or ""):\n'
                '        kb.button(text=f"🙋 Для себя · @{callback.from_user.username}", callback_data=f"myname:{token}")\n'
                '    kb.button(text="Отмена", callback_data=f"cat:{product.category_id}")\n'
                '    kb.adjust(1)\n'
                '    await callback.message.answer(\n'
                '        f"⭐ <b>{escape(product.name)}</b> · {activation_price(product)}\\n\\n"\n'
                '        f"{escape(product.activation_prompt)}\\n\\n"\n'
                '        "Отправьте только @username. Пароль, номер телефона и код входа не нужны.",\n'
                '        reply_markup=kb.as_markup(), disable_web_page_preview=True)\n'
                '    await callback.answer()\n'
                '\n'
                '\n'
            ),
            (
                'async def begin(callback: CallbackQuery, session, state: FSMContext, product, *, single=False):\n'
                '    if (not callback.message or callback.message.chat.id != callback.from_user.id\n'
                '            or not await available(session, product)):\n'
                '        return await callback.answer("Откройте доступный товар в личном чате с ботом.", show_alert=True)\n'
                '    clear_pending_input(callback.from_user.id)\n'
                '    await state.clear()\n'
                '    await state.set_data({"owner": callback.from_user.id, "offer": snapshot(product), "single": single})\n'
                '    if product.activation_quantity:\n'
                '        await _packages(callback.message, state, product)\n'
                '    else:\n'
                '        await _ask_name(callback.message, callback.from_user, state, product, 1)\n'
                '    await callback.answer()\n'
                '\n'
                '\n'
                'async def _packages(target, state, product):\n'
                '    draft = await state.get_data()\n'
                '    token = secrets.token_hex(10)\n'
                '    await state.update_data(token=token, quantity=None, recipient=None)\n'
                '    await state.set_state(Recipient.packages)\n'
                '    kb = InlineKeyboardBuilder()\n'
                '    for count in PACKS:\n'
                '        kb.button(text=f"⭐ {count} Stars · {activation_price(product, count)}",\n'
                '                  callback_data=f"starqty:{count}:{token}")\n'
                '    kb.button(text="✍️ Своё количество", callback_data=f"starqty:custom:{token}")\n'
                '    back = "back:catalog" if draft.get("single") else f"cat:{product.category_id}"\n'
                '    kb.button(text="⬅️ Назад", callback_data=back)\n'
                '    kb.adjust(1)\n'
                '    await target.answer(\n'
                '        f"🌟 <b>{escape(product.name)}</b>\\n\\n"\n'
                '        "Звёзды для себя или в подарок по <code>@username</code>.\\n"\n'
                '        f"Выберите пакет или введите своё количество от {MIN_UNITS} до 1 000 000.",\n'
                '        reply_markup=kb.as_markup())\n'
                '\n'
                '\n'
                'def _back(token):\n'
                '    kb = InlineKeyboardBuilder()\n'
                '    kb.button(text="⬅️ Назад", callback_data=f"starqty:back:{token}")\n'
                '    return kb.as_markup()\n'
                '\n'
                '\n'
                'async def _ask_name(target, sender, state, product, quantity):\n'
                '    token = secrets.token_hex(10)\n'
                '    await state.update_data(quantity=quantity, recipient=None, token=token)\n'
                '    await state.set_state(Recipient.entering)\n'
                '    kb = InlineKeyboardBuilder()\n'
                '    if username(sender.username or ""):\n'
                '        kb.button(text=f"🙋 Для себя · @{sender.username}", callback_data=f"myname:{token}")\n'
                '    if product.activation_quantity:\n'
                '        title = f"Количество: <b>{quantity} ⭐</b> · {activation_price(product, quantity)}"\n'
                '        kb.button(text="⬅️ Назад", callback_data=f"starqty:back:{token}")\n'
                '    else:\n'
                '        title = f"⭐ <b>{escape(product.name)}</b> · {activation_price(product)}"\n'
                '        kb.button(text="Отмена", callback_data=f"cat:{product.category_id}")\n'
                '    kb.adjust(1)\n'
                '    await target.answer(\n'
                '        f"{title}\\n\\n{escape(product.activation_prompt)}\\n\\n"\n'
                '        "Отправьте только @username. Пароль, номер телефона и код входа не нужны.",\n'
                '        reply_markup=kb.as_markup(), disable_web_page_preview=True)\n'
                '\n'
                '\n'
                'async def _current(target, session, state, data):\n'
                '    offer = data.get("offer") or {}\n'
                '    product = await session.get(Product, offer["product_id"]) if offer else None\n'
                '    if (not await available(session, product) or snapshot(product) != offer\n'
                '            or data.get("owner") != target.chat.id):\n'
                '        await state.clear()\n'
                '        await target.answer("Карточка изменилась. Выберите товар заново в /catalog.")\n'
                '        return None\n'
                '    return product\n'
                '\n'
                '\n'
                'def _parse_count(value):\n'
                '    value = value.strip()\n'
                '    if not re.fullmatch(r"(?:[0-9]{1,7}|[0-9]{1,3}(?:[ \\u00a0\\u202f][0-9]{3}){1,2})", value):\n'
                '        return None\n'
                '    count = int("".join(value.split()))\n'
                '    return count if MIN_UNITS <= count <= MAX_UNITS else None\n'
                '\n'
                '\n'
                '@router.callback_query(F.data.startswith("starqty:"))\n'
                'async def pick_count(callback: CallbackQuery, session, state: FSMContext):\n'
                '    parts = callback.data.split(":")\n'
                '    data = await state.get_data()\n'
                '    step = await state.get_state()\n'
                '    if (not callback.message or callback.from_user.id != callback.message.chat.id\n'
                '            or len(parts) != 3 or data.get("token") != parts[2]\n'
                '            or data.get("owner") != callback.from_user.id or not data.get("offer", {}).get("quantity_enabled")):\n'
                '        return await callback.answer("Кнопка устарела. Откройте последнее сообщение или /catalog.", show_alert=True)\n'
                '    action = parts[1]\n'
                '    if action == "back":\n'
                '        valid = step in {Recipient.custom.state, Recipient.entering.state, Recipient.checking.state}\n'
                '    elif action == "edit":\n'
                '        valid = step == Recipient.checking.state\n'
                '    else:\n'
                '        valid = step == Recipient.packages.state and (action == "custom" or action in map(str, PACKS))\n'
                '    if not valid:\n'
                '        return await callback.answer("Снова выберите количество в каталоге.", show_alert=True)\n'
                '    await callback.answer()\n'
                '    product = await _current(callback.message, session, state, data)\n'
                '    if not product:\n'
                '        return\n'
                '    if action == "back":\n'
                '        return await _packages(callback.message, state, product)\n'
                '    if action == "custom":\n'
                '        token = secrets.token_hex(10)\n'
                '        await state.update_data(token=token)\n'
                '        await state.set_state(Recipient.custom)\n'
                '        return await callback.message.answer(\n'
                '            "✍️ Введите количество звёзд от 50 до 1 000 000 целым числом. Например, 350.",\n'
                '            reply_markup=_back(token))\n'
                '    count = data.get("quantity") if action == "edit" else int(action)\n'
                '    if valid_quantity(product, count):\n'
                '        await _ask_name(callback.message, callback.from_user, state, product, count)\n'
                '\n'
                '\n'
                '@router.message(Recipient.packages, F.chat.type == "private", F.text, ~F.text.startswith("/"))\n'
                '@router.message(Recipient.custom, F.chat.type == "private", F.text, ~F.text.startswith("/"))\n'
                'async def enter_count(message: Message, session, state: FSMContext):\n'
                '    data = await state.get_data()\n'
                '    count = _parse_count(message.text)\n'
                '    if count is None:\n'
                '        await state.set_state(Recipient.custom)\n'
                '        return await message.answer("Введите целое число от 50 до 1 000 000. Например, 350.",\n'
                '                                    reply_markup=_back(data["token"]))\n'
                '    product = await _current(message, session, state, data)\n'
                '    if product and product.activation_quantity:\n'
                '        await _ask_name(message, message.from_user, state, product, count)\n'
                '\n'
                '\n'
            ),
            1,
        ),
        (
            (
                '    offer = data.get("offer", {})\n'
                '    product = await session.get(Product, offer["product_id"]) if offer else None\n'
                '    if (not await available(session, product) or snapshot(product) != offer\n'
                '            or data.get("owner") != target.chat.id):\n'
                '        await state.clear()\n'
                '        await target.answer("Карточка изменилась. Выберите товар заново в /catalog.")\n'
                '        return\n'
            ),
            (
                '    product = await _current(target, session, state, data)\n'
                '    quantity = data.get("quantity")\n'
                '    if not product or not valid_quantity(product, quantity):\n'
                '        return\n'
                '    total = activation_total(product, quantity)\n'
                '    count_line = f"Количество: <b>{quantity} ⭐</b>\\n" if product.activation_quantity else ""\n'
            ),
            1,
        ),
        (
            (
                '    kb.button(text=f"⭐ Оплатить · {star_amount(product.price)} Stars", callback_data=f"actpay:stars:{token}")'
            ),
            (
                '    kb.button(text=f"⭐ Оплатить · {star_amount(total)} Stars", callback_data=f"actpay:stars:{token}")'
            ),
            1,
        ),
        (
            (
                'if balance >= product.price:'
            ),
            (
                'if balance >= total:'
            ),
            1,
        ),
        (
            (
                '    kb.button(text="✏️ Изменить получателя", callback_data=f"product:{product.id}")'
            ),
            (
                '    if product.activation_quantity:\n'
                '        kb.button(text="✏️ Изменить получателя", callback_data=f"starqty:edit:{token}")\n'
                '        kb.button(text="🔢 Изменить количество", callback_data=f"starqty:back:{token}")\n'
                '    else:\n'
                '        kb.button(text="✏️ Изменить получателя", callback_data=f"product:{product.id}")'
            ),
            1,
        ),
        (
            (
                '    kb.button(text="Отмена", callback_data=f"cat:{product.category_id}")\n'
                '    kb.adjust(1)\n'
                '    await target.answer(\n'
                '        f"<b>'
            ),
            (
                '    kb.button(text="Отмена", callback_data="back:catalog" if data.get("single") else f"cat:{product.category_id}")\n'
                '    kb.adjust(1)\n'
                '    await target.answer(\n'
                '        f"<b>'
            ),
            1,
        ),
        (
            (
                '{escape(product.name)}\\n🎁'
            ),
            (
                '{escape(product.name)}\\n{count_line}🎁'
            ),
            1,
        ),
        (
            (
                'К оплате: <b>{activation_price(product)}</b>'
            ),
            (
                'К оплате: <b>{activation_price(product, quantity)}</b>'
            ),
            1,
        ),
        (
            (
                'data["offer"]["product_id"], 1, activation=data'
            ),
            (
                'data["offer"]["product_id"], data["quantity"], activation=data'
            ),
            1,
        ),
        (
            (
                '        await target.answer("Введите одно имя, например <code>@example_user</code>. "\n'
                '                            "Нужны латинские буквы, цифры или подчёркивание. Отмена — /cancel.")'
            ),
            (
                '        draft = await state.get_data()\n'
                '        markup = _back(draft["token"]) if draft.get("offer", {}).get("quantity_enabled") else None\n'
                '        await target.answer("Введите одно имя, например <code>@example_user</code>. "\n'
                '                            "Нужны латинские буквы, цифры или подчёркивание. Отмена — /cancel.",\n'
                '                            reply_markup=markup)'
            ),
            1,
        ),
        (
            (
                'def _back(token):\n'
                '    kb = InlineKeyboardBuilder()\n'
                '    kb.button(text="⬅️ Назад", callback_data=f"starqty:back:{token}")\n'
                '    return kb.as_markup()'
            ),
            (
                'def _back(token, own_name=None):\n'
                '    kb = InlineKeyboardBuilder()\n'
                '    if username(own_name or ""):\n'
                '        kb.button(text=f"🙋 Для себя · @{own_name}", callback_data=f"myname:{token}")\n'
                '    kb.button(text="⬅️ Назад", callback_data=f"starqty:back:{token}")\n'
                '    kb.adjust(1)\n'
                '    return kb.as_markup()'
            ),
            1,
        ),
        (
            (
                '        markup = _back(draft["token"]) if draft.get("offer", {}).get("quantity_enabled") else None'
            ),
            (
                '        own_name = getattr(target.from_user, "username", None) if not target.from_user.is_bot else None\n'
                '        markup = _back(draft["token"], own_name) if draft.get("offer", {}).get("quantity_enabled") else None'
            ),
            1,
        ),
        (
            (
                '    await target.answer(\n'
                '        f"<b>Проверьте получателя перед оплатой</b>'
            ),
            (
                '    if product.activation_quantity:\n'
                '        return await target.answer(\n'
                '            f"💳 <b>Оплата · {escape(product.name)}</b>\\n\\n"\n'
                '            f"{count_line}Получатель: <b>@{name}</b>\\n"\n'
                '            f"К оплате: <b>{activation_price(product, quantity)}</b>\\n\\n"\n'
                '            "Выберите способ оплаты. После оплаты заказ получит администратор для ручной выдачи.",\n'
                '            reply_markup=kb.as_markup(), disable_web_page_preview=True)\n'
                '    await target.answer(\n'
                '        f"<b>Проверьте получателя перед оплатой</b>'
            ),
            1,
        ),
    ],
    'bot/handlers/orders.py': [
        (
            (
                'from services.activations import available, snapshot, star_amount as _stars_for_rubles, username'
            ),
            (
                'from services.activations import (available, snapshot, star_amount as _stars_for_rubles, username,\n'
                '                                  activation_total, valid_quantity, quantity_line)'
            ),
            1,
        ),
        (
            (
                'if (not activation or quantity != 1 or activation.get("owner") != tg'
            ),
            (
                'if (not activation or not valid_quantity(product, quantity)\n'
                '                or activation.get("quantity", 1) != quantity or activation.get("owner") != tg'
            ),
            1,
        ),
        (
            (
                'price=float(product.price) * quantity, quantity=quantity, status=status,'
            ),
            (
                'price=activation_total(product, quantity) if activation else float(product.price) * quantity,\n'
                '        quantity=quantity, status=status,'
            ),
            1,
        ),
        (
            (
                'description=(f"Заказ #{order.id} · для @{order.recipient_username} · ручная активация"'
            ),
            (
                'description=(f"Заказ #{order.id} · {quantity} шт. · для @{order.recipient_username} · ручная выдача"'
            ),
            1,
        ),
        (
            (
                'if (not await available(session, item) or item.price != order.price'
            ),
            (
                'if (not await available(session, item) or not valid_quantity(item, order.quantity)\n'
                '                or activation_total(item, order.quantity) != order.price'
            ),
            1,
        ),
        (
            (
                'f"Получатель: <code>@{order.recipient_username}</code>'
            ),
            (
                'f"{quantity_line(order)}Получатель: <code>@{order.recipient_username}</code>'
            ),
            2,
        ),
        (
            (
                '    total_price = float(product.price) * quantity'
            ),
            (
                '    total_price = activation_total(product, quantity) if activation else float(product.price) * quantity'
            ),
            1,
        ),
    ],
    'bot/handlers/admin/activations.py': [
        (
            (
                '        kb.button(text=f"{icon} #{order.id} · @{order.recipient_username} · {order.activation_title[:22]}",'
            ),
            (
                '        count = f"{order.quantity} ⭐ · " if (order.quantity or 1) > 1 else ""\n'
                '        kb.button(text=f"{icon} #{order.id} · {count}@{order.recipient_username} · {order.activation_title[:22]}",'
            ),
            1,
        ),
    ],
    'bot/handlers/purchases.py': [
        (
            (
                '        await callback.answer(f"Заказ #{order.id} для @{order.recipient_username}\\n{status}", show_alert=True)'
            ),
            (
                '        amount = f"{order.quantity} ⭐ · " if (order.quantity or 1) > 1 else ""\n'
                '        await callback.answer(f"Заказ #{order.id} · {amount}для @{order.recipient_username}\\n{status}", show_alert=True)'
            ),
            1,
        ),
    ],
    'bot/handlers/admin/dashboard.py': [
        (
            (
                '        if product.activation_stars_only:\n'
                '            from services.activations import star_amount'
            ),
            (
                '        if product.activation_quantity:\n'
                '            delivery = "Количество звёзд → @username"\n'
                '            price += " за 1 000 ⭐"\n'
                '        elif product.activation_stars_only:\n'
                '            from services.activations import star_amount'
            ),
            1,
        ),
        (
            (
                '    await state.update_data(price_product_id=product_id)'
            ),
            (
                '    await state.update_data(price_product_id=product_id, price_is_rate=product.activation_quantity)\n'
                '    unit = " за 1 000 ⭐" if product.activation_quantity else ""'
            ),
            1,
        ),
        (
            (
                'цену для «{escape(product.name)}» в рублях.'
            ),
            (
                'цену для «{escape(product.name)}»{unit} в рублях.'
            ),
            1,
        ),
        (
            (
                '    product = await session.get(Product, product_id) if product_id else None\n'
                '    if not product:\n'
                '        await state.clear()\n'
                '        await message.answer("Товар не найден. Открой управление товарами ещё раз.")'
            ),
            (
                '    product = await session.get(Product, product_id, with_for_update=True) if product_id else None\n'
                '    if not product or product.activation_quantity != data.get("price_is_rate", False):\n'
                '        await state.clear()\n'
                '        await message.answer("Товар изменился или удалён. Открой управление товарами ещё раз.")'
            ),
            1,
        ),
        (
            (
                '    warning = ""\n'
                '    if product.supplier_cost'
            ),
            (
                '    warning = "\\nЦена указана за 1 000 ⭐." if product.activation_quantity else ""\n'
                '    if product.supplier_cost'
            ),
            1,
        ),
        (
            (
                '    note = "\\nЦена закреплена вручную и не будет изменяться при синхронизации поставщика."'
            ),
            (
                '    note = "\\nЦена закреплена вручную и не будет изменяться при синхронизации поставщика."\n'
                '    if product.activation_quantity:\n'
                '        note += "\\nЦена указана за 1 000 ⭐."'
            ),
            1,
        ),
        (
            (
                '                block += f"\\n🎁 Получатель: <code>@{escape(order.recipient_username)}</code>"'
            ),
            (
                '                if (order.quantity or 1) > 1:\n'
                '                    block += f"\\nКоличество: <b>{order.quantity} ⭐</b>"\n'
                '                block += f"\\n🎁 Получатель: <code>@{escape(order.recipient_username)}</code>"'
            ),
            1,
        ),
    ],
    'bot/handlers/admin/products.py': [
        (
            (
                'from services.activations import DEFAULT_PROMPT, SHOP_PROMPT, star_amount'
            ),
            (
                'from services.activations import DEFAULT_PROMPT, SHOP_PROMPT, UNITS_PROMPT, pack_total, star_amount'
            ),
            1,
        ),
        (
            (
                '    choices = [\n'
                '        ("⭐ Telegram Premium · по @username", f"edititem:stars:{token}"),\n'
                '        ("✍️ По @username · способы магазина", f"edititem:shop:{token}"),\n'
                '        ("🔑 Выдача ключей со склада", f"edititem:keys:{token}"),\n'
                '        ("Отмена", back(pid)),\n'
                '    ]'
            ),
            (
                '    bulk = data.get("bulk", False)\n'
                '    if bulk:\n'
                '        text += ("\\n\\n⭐ Сначала количество звёзд, затем @username. "\n'
                '                 f"Цена за 1 000 ⭐ — {data[\'price\']:.2f} ₽. Итого округляется вверх до рубля. "\n'
                '                 f"Например, 50 ⭐ — {pack_total(data[\'price\'], 50)} ₽.\\n"\n'
                '                 "Теперь выбери режим оплаты для ручной выдачи.")\n'
                '    choices = [\n'
                '        ("✅ Количество звёзд включено · выключить" if bulk else "⭐ Количество звёзд → @username",\n'
                '         f"edititem:quantity:{token}"),\n'
                '        ("⭐ По @username · оплата Stars" if bulk else "⭐ Telegram Premium · по @username",\n'
                '         f"edititem:stars:{token}"),\n'
                '        ("✍️ По @username · способы магазина", f"edititem:shop:{token}"),\n'
                '    ]\n'
                '    if not bulk:\n'
                '        choices.append(("🔑 Выдача ключей со склада", f"edititem:keys:{token}"))\n'
                '    choices.append(("Отмена", back(pid)))'
            ),
            1,
        ),
        (
            (
                'old_stars=p.activation_stars_only, token=token))'
            ),
            (
                'old_stars=p.activation_stars_only, old_bulk=p.activation_quantity,\n'
                '                                  bulk=p.activation_quantity, token=token))'
            ),
            1,
        ),
        (
            (
                '    if prompt and data["kind"] == "stars":'
            ),
            (
                '    if data.get("bulk"):\n'
                '        price += " за 1 000 ⭐ · сумма округляется вверх до рубля"\n'
                '        price += f"\\n50 ⭐ — {pack_total(data[\'price\'], 50)} ₽ · 250 ⭐ — {pack_total(data[\'price\'], 250)} ₽"\n'
                '        price += "\\nКоличество от 50 до 1 000 000 → @username"\n'
                '    elif prompt and data["kind"] == "stars":'
            ),
            1,
        ),
        (
            (
                'Теперь отправь цену в рублях, например 990 или 990,50.'
            ),
            (
                'Отправь цену в рублях. Для звёзд укажи цену за 1 000 ⭐, например 1352.'
            ),
            1,
        ),
        (
            (
                '^edititem:(stars|shop|keys|default|save)'
            ),
            (
                '^edititem:(stars|shop|keys|quantity|default|save)'
            ),
            1,
        ),
        (
            (
                '    if action == "default":\n'
                '        example = DEFAULT_PROMPT if data["kind"] == "stars" else SHOP_PROMPT\n'
                '        await _preview(callback.message, state, data.get("old") or example)'
            ),
            (
                '    bulk = bool(data.get("bulk"))\n'
                '    if action == "quantity":\n'
                '        await state.update_data(bulk=not bulk, token=secrets.token_hex(8))\n'
                '        await _kind(callback.message, state, edit=True)\n'
                '        return await callback.answer()\n'
                '    current = data.get("old") if bulk == bool(data.get("old_bulk")) else None\n'
                '    if action == "default":\n'
                '        example = UNITS_PROMPT if bulk else DEFAULT_PROMPT if data["kind"] == "stars" else SHOP_PROMPT\n'
                '        await _preview(callback.message, state, current or example)'
            ),
            1,
        ),
        (
            (
                '    elif action == "keys":\n'
                '        await state.update_data(kind=action)'
            ),
            (
                '    elif action == "keys":\n'
                '        if bulk:\n'
                '            return await callback.answer("Выбери ручную выдачу.", show_alert=True)\n'
                '        await state.update_data(kind=action)'
            ),
            1,
        ),
        (
            (
                '        example = DEFAULT_PROMPT if action == "stars" else SHOP_PROMPT\n'
                '        label = "Оставить текущий текст" if data.get("old") else "Взять пример"'
            ),
            (
                '        example = UNITS_PROMPT if bulk else DEFAULT_PROMPT if action == "stars" else SHOP_PROMPT\n'
                '        label = "Оставить текущий текст" if current else "Взять пример"\n'
                '        moment = "после выбора количества звёзд" if bulk else "сразу после выбора товара"'
            ),
            1,
        ),
        (
            (
                '            "✍️ Напиши сообщение покупателю. Бот покажет его сразу после выбора товара. "'
            ),
            (
                '            f"✍️ Напиши сообщение покупателю. Бот покажет его {moment}. "'
            ),
            1,
        ),
        (
            (
                '                or p.activation_stars_only != data["old_stars"] or p.price != data["price"]):'
            ),
            (
                '                or p.activation_quantity != data["old_bulk"]\n'
                '                or p.activation_stars_only != data["old_stars"] or p.price != data["price"]):'
            ),
            1,
        ),
        (
            (
                '    p.activation_prompt = data["prompt"]'
            ),
            (
                '    p.activation_quantity = bool(data.get("bulk") and data.get("prompt"))\n'
                '    p.activation_prompt = data["prompt"]'
            ),
            1,
        ),
        (
            (
                '    if p.activation_prompt:\n'
                '        text += "\\nПосле оплаты заказ'
            ),
            (
                '    if p.activation_quantity:\n'
                '        text += f"\\n⭐ Количество → @username · {p.price:.2f} ₽ за 1 000 звёзд."\n'
                '    if p.activation_prompt:\n'
                '        text += "\\nПосле оплаты заказ'
            ),
            1,
        ),
    ],
}

if __name__ == "__main__":
    main()
