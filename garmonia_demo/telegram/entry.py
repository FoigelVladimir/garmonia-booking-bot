CALCULATE_BUTTON = "🔥 Калькулятор"
REQUESTS_BUTTON = "📋 Мои заявки"
FALLBACK_BUTTON = "⚙️ Запись без калькулятора"
NEW_CALCULATION = "new_calculation"
WELCOME_TITLE = "Гармония · баня и коттедж"
WELCOME_MESSAGE = (
    f"{WELCOME_TITLE}\n"
    "Соберите свой визит в конструкторе ниже — выберите дату, часы и дополнения, "
    "чтобы сразу увидеть расчёт стоимости и отправить заявку."
)


def new_calculation_row():
    return [{"text": "🔄 Сделать новый расчёт", "callback_data": NEW_CALCULATION}]


def register_menu(call):
    call("setMyCommands", {"commands": [
        {"command": "start", "description": "🔥 Открыть калькулятор отдыха"},
        {"command": "my", "description": "📋 Мои заявки и статус брони"},
        {"command": "rules", "description": "📜 Правила отдыха"},
        {"command": "simple", "description": "⚙️ Запись без калькулятора"},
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
