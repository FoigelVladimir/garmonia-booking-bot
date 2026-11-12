CALCULATE_BUTTON = "🔥 Калькулятор"
REQUESTS_BUTTON = "📋 Мои заявки"
FALLBACK_BUTTON = "⚙️ Не открылся калькулятор? Оформить в 2 клика"
NEW_CALCULATION = "new_calculation"
WELCOME_MESSAGE = (
    "🌲 Добро пожаловать в «Гармонию»!\n"
    "Соберите свой идеальный отдых в калькуляторе ниже — выберите дату, баню, чан или коттедж, "
    "чтобы сразу увидеть точную стоимость и оставить заявку 👇"
)


def reply_keyboard():
    return {
        "keyboard": [[{"text": CALCULATE_BUTTON}, {"text": REQUESTS_BUTTON}], [{"text": FALLBACK_BUTTON}]],
        "resize_keyboard": True,
        "is_persistent": True,
    }


def new_calculation_row():
    return [{"text": "🔄 Сделать новый расчёт", "callback_data": NEW_CALCULATION}]


def register_menu(call):
    call("setMyCommands", {"commands": [
        {"command": "start", "description": "🔥 Открыть калькулятор бани и коттеджа"},
        {"command": "my", "description": "📋 Мои заявки и статус брони"},
        {"command": "rules", "description": "📜 Правила отдыха"},
    ]})
    call("setChatMenuButton", {"menu_button": {"type": "commands"}})


def setup_profile(call):
    register_menu(call)
    call("setMyDescription", {"description": (
        "Банный комплекс «Гармония». Отправьте любое сообщение или выберите /start, "
        "чтобы рассчитать стоимость бани и коттеджа. Статус заявки можно посмотреть через /my."
    )})
    call("setMyShortDescription", {
        "short_description": "Расчёт стоимости и заявки на баню и коттедж в комплексе «Гармония».",
    })
