CALCULATE_BUTTON = "🔥 Калькулятор"
REQUESTS_BUTTON = "📋 Мои заявки"
WELCOME_TITLE = "🌲 Гармония · баня и коттедж"
WELCOME_MESSAGE = (
    f"{WELCOME_TITLE}\n"
    "🧖‍♂️ Баня и 🏡 коттедж. Выберите дату, часы и дополнения в конструкторе ниже, "
    "чтобы увидеть расчёт стоимости и отправить заявку. ✨"
)


def register_menu(call):
    call("setMyCommands", {"commands": [
        {"command": "start", "description": "🔥 Открыть калькулятор отдыха"},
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
