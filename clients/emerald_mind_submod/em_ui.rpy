# -*- coding: utf-8 -*-
# Project Emerald Mind - Native Settings Screens & Spacious 9-Slice Reply Box
# Strictly Python 2.7.10 / Ren'Py 6.99 compatible (UTF-8 without BOM).

init 10 python:
    def mas_ai_open_dashboard():
        try:
            import webbrowser
            url = em_backend_url() + "/dashboard"
            if not (url.startswith("http://") or url.startswith("https://")):
                return False
            webbrowser.open(url)
            mas_ai_log_action("client.dashboard.open", details={"url": url})
            renpy.notify(em_t(u"ui.opening_dashboard", u"Emerald Mind: Открываю Web Dashboard..."))
            return True
        except Exception:
            return False

    def mas_ai_toggle_vision_privacy():
        nxt = not bool(getattr(persistent, "_em_vision_privacy", False))
        em_set_persistent("vision_privacy", nxt)
        mas_ai_log_action("client.vision.privacy_toggle", details={"privacy_mode": nxt})
        MasAiWorkerThread(em_http_request, args=("POST", "/api/perception/vision/toggle", {"privacy_mode": nxt}, 5.0)).start()
        try:
            renpy.restart_interaction()
        except Exception:
            pass
        return nxt

    def mas_ai_cycle_vision_monitor():
        nxt = "all" if str(getattr(persistent, "_em_vision_monitor_mode", "primary") or "primary") == "primary" else "primary"
        em_set_persistent("vision_monitor_mode", nxt)
        try:
            renpy.restart_interaction()
        except Exception:
            pass
        return nxt

    def em_game_emptydesk_hook():
        if not bool(getattr(persistent, "_em_game_emptydesk_enabled", True)):
            return False
        poll_fn = getattr(store, "em_gp_poll_async", None)
        if callable(poll_fn):
            try:
                poll_fn(min_interval=0.0)
            except Exception:
                pass
        return True

    def _em_safe_str(val, max_len=120):
        u_txt = em_to_unicode(val).strip()
        return u_txt[:max_len]

    def _em_safe_change_language(lang):
        lang_code = u"ru" if lang == "russian" else (u"zh" if lang in ("zh", "chinese", "schinese") else u"en")
        try:
            renpy.game.preferences.language = lang
            persistent._em_ui_language = lang_code
            renpy.save_persistent()
        except Exception:
            pass
        try:
            sdir = _em_get_submod_dir() if callable(getattr(store, "_em_get_submod_dir", None)) else None
            if sdir:
                pfile = os.path.join(sdir, "submod_prefs.json")
                data = _em_load_submod_prefs() if callable(getattr(store, "_em_load_submod_prefs", None)) else {}
                if not hasattr(data, "get"):
                    data = {}
                data["language"] = lang_code
                with open(pfile, "wb") as fh:
                    fh.write(json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))
                rt = _em_cfg_get_rt() if callable(getattr(store, "_em_cfg_get_rt", None)) else None
                if rt is not None:
                    rt.invalidate_json_cache(pfile)
        except Exception:
            pass
        try:
            renpy.notify(em_t(u"ui.lang_saved", u"Язык сохранён и применится после перезапуска игры"))
            renpy.restart_interaction()
        except Exception:
            pass

    def _em_set_weather_city(city_text):
        cleaned = _em_safe_str(city_text, 80)
        if not cleaned:
            return
        persistent._em_geolocation = cleaned
        renpy.save_persistent()
        try:
            safe_city = mas_ai_prepare_for_renpy(cleaned)
            renpy.notify(em_t(u"ui.city_updated", u"Город для погоды обновлён: {city}").format(city=safe_city))
        except Exception:
            pass

    def _em_set_backend_url(url_text):
        cleaned = _em_safe_str(url_text, 160)
        if not cleaned:
            return
        em_set_persistent("backend_url", cleaned.rstrip("/"))
        renpy.save_persistent()
        try:
            renpy.notify(em_t(u"ui.backend_updated", u"Адрес бэкенда обновлён"))
        except Exception:
            pass

    def _em_toggle_setting(short_key):
        cur = bool(getattr(persistent, "_em_" + short_key, True))
        em_set_persistent(short_key, not cur)
        renpy.save_persistent()

    def _em_cycle_game_style_mode():
        cur = str(getattr(persistent, "_em_game_style_mode", "meta") or "meta")
        nxt = "lore" if cur == "meta" else "meta"
        em_set_persistent("game_style_mode", nxt)
        renpy.save_persistent()
        try:
            renpy.notify(em_t(u"ui.game_style_updated", u"Стиль Моники в играх: {mode}").format(mode=(em_t(u"ui.style_lore", u"Погружение в лор") if nxt == "lore" else em_t(u"ui.style_meta", u"Мета-Моника"))))
        except Exception:
            pass

    def _em_start_watch_together_from_settings():
        try:
            if hasattr(store, "MASEventList") and hasattr(store, "mas_inEVL"):
                if not store.mas_inEVL("monika_ai_watch_together"):
                    store.MASEventList.push("monika_ai_watch_together")
            renpy.notify(em_t(u"ui.watch_queued", u"Киновечер добавлен в очередь событий"))
        except Exception:
            pass

    def _em_open_cinema_dashboard():
        fn = getattr(store, "em_wt_open_cinema_dashboard", None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass

    def _em_recall_monika_from_game():
        act_fn = getattr(store, "em_gp_recall_button_action", None)
        post_fn = getattr(store, "em_gp_post_recall", None)
        if callable(post_fn):
            try:
                post_fn("settings_recall")
            except Exception:
                pass
        if callable(act_fn):
            try:
                act_fn()
            except renpy.display.core.EndInteraction:
                raise
            except renpy.game.CONTROL_EXCEPTIONS:
                raise
            except Exception:
                pass

    def _em_open_spaceroom_chat_btn():
        try:
            if callable(getattr(store, "mas_ai_prepare_spaceroom_chat", None)):
                store.mas_ai_prepare_spaceroom_chat()
            renpy.end_interaction(True)
        except renpy.display.core.EndInteraction:
            raise
        except renpy.game.CONTROL_EXCEPTIONS:
            raise
        except Exception:
            pass

    def _em_input_tick():
        """Timer callback for em_input_screen: strictly returns None."""
        if hasattr(store, "mas_ai_poll_file_drop_queue"):
            try:
                store.mas_ai_poll_file_drop_queue(False)
            except Exception:
                pass
        return None

screen em_setting_pane():
    python:
        _city_raw = getattr(persistent, "_em_geolocation", None) or getattr(persistent, "mas_geolocation", u"")
        _city_disp = mas_ai_prepare_for_renpy(_em_safe_str(_city_raw, 60) or u"-")
        _backend_disp = mas_ai_prepare_for_renpy(_em_safe_str(em_backend_url(), 80))
        _voice_disp = em_t(u"ui.voice_on_short", u"ВКЛ") if bool(getattr(persistent, "_em_voice_enabled", False)) else em_t(u"ui.voice_silent_short", u"Silent")

    vbox:
        xmaximum 820
        xfill True
        spacing 6

        text em_t(u"ui.pane_status", u"Бэкенд: {backend}  |  Голос: {voice}  |  Город: {city}").format(backend=_backend_disp, voice=_voice_disp, city=_city_disp):
            size 18

        textbutton em_t(u"ui.pane_open_settings", u"> Параметры и настройки Emerald Mind"):
            action Show("em_setting")

        textbutton em_t(u"ui.pane_open_dashboard", u"> Открыть Web Dashboard в браузере"):
            action Function(mas_ai_open_dashboard)

        textbutton em_t(u"ui.pane_open_notifs", u"> Настройка уведомлений MAS (Toast / DND / Звук)"):
            action Show("mas_ai_notifications_settings")

        hbox:
            spacing 16
            textbutton em_t(u"ui.pane_watch", u"> Киновечер с Моникой"):
                action Function(_em_start_watch_together_from_settings)
            textbutton em_t(u"ui.pane_cinema", u"> Кинозал (Web)"):
                action Function(_em_open_cinema_dashboard)

screen em_setting():
    default tooltip = Tooltip(u"")
    python:
        _pal = em_ui_palette()
        _chk_prefix = _pal["check_prefix"]
        _min_min = int(getattr(persistent, "_em_proactive_interval_min", 600) or 600) // 60
        _max_min = int(getattr(persistent, "_em_proactive_interval_max", 1800) or 1800) // 60
        _wait_batch = (getattr(persistent, "_em_tts_prefetch_mode", "all_blocking") == "all_blocking")
        _city_raw = getattr(persistent, "_em_geolocation", None) or getattr(persistent, "mas_geolocation", u"")
        _city_disp = mas_ai_prepare_for_renpy(_em_safe_str(_city_raw, 60) or u"-")
        _backend_disp = mas_ai_prepare_for_renpy(_em_safe_str(em_backend_url(), 80))

    modal True
    zorder 90

    use em_outer_frame(1040, 620, 0.5, 0.5):
        use em_inner_viewport(1000, 480):
            use em_divider(em_t(u"ui.div_core", u"Основные и Диалог"))

            hbox:
                style_prefix _chk_prefix
                spacing 10
                text em_t(u"ui.lang_label", u"Язык интерфейса: ") color _pal["text_color"] yalign 0.5
                textbutton em_t(u"ui.lang_ru", u"Русский"):
                    selected (getattr(renpy.game.preferences, "language", None) == "russian")
                    action Function(_em_safe_change_language, "russian")
                    hovered tooltip.Action(em_t(u"ui.lang_ru_tt", u"Сохранить русский язык интерфейса (после перезапуска)"))
                textbutton em_t(u"ui.lang_en", u"English"):
                    selected (getattr(renpy.game.preferences, "language", None) is None)
                    action Function(_em_safe_change_language, None)
                    hovered tooltip.Action(em_t(u"ui.lang_en_tt", u"Сохранить английский язык интерфейса (после перезапуска)"))

            hbox:
                style_prefix _chk_prefix
                textbutton em_t(u"ui.proactive", u"Проактивность в комнате: {val}").format(val=bool(getattr(persistent, "_em_proactive_enabled", True))):
                    selected bool(getattr(persistent, "_em_proactive_enabled", True))
                    action Function(_em_toggle_setting, "proactive_enabled")
                    hovered tooltip.Action(em_t(u"ui.proactive_tt", u"Разрешить Монике самой начинать живую беседу в перерывах"))

            hbox:
                style_prefix _chk_prefix
                textbutton em_t(u"ui.afk", u"Защита от AFK (15+ мин): {val}").format(val=bool(getattr(persistent, "_em_afk_protection", True))):
                    selected bool(getattr(persistent, "_em_afk_protection", True))
                    action Function(_em_toggle_setting, "afk_protection")
                    hovered tooltip.Action(em_t(u"ui.afk_tt", u"Не беспокоить проактивными репликами, если игрок отошёл от ПК"))

            hbox:
                style_prefix _chk_prefix
                textbutton em_t(u"ui.interval", u"Интервал тишины: {min} - {max} мин").format(min=_min_min, max=_max_min):
                    action Show("mas_ai_interval_select")
                    hovered tooltip.Action(em_t(u"ui.interval_tt", u"Настроить минимальный и максимальный интервал между проактивными мыслями"))

            hbox:
                style_prefix _chk_prefix
                textbutton em_t(u"ui.gift_refusals", u"Строгие отказы MAS на подарки: {val}").format(val=bool(getattr(persistent, "_em_strict_gift_refusals", True))):
                    selected bool(getattr(persistent, "_em_strict_gift_refusals", True))
                    action Function(_em_toggle_setting, "strict_gift_refusals")
                    hovered tooltip.Action(em_t(u"ui.gift_refusals_tt", u"Учитывать полный запас кофе/печенья и дневные лимиты при реакции Моники"))

            hbox:
                style_prefix _chk_prefix
                textbutton em_t(u"ui.bug_icon", u"Иконка багрепорта (МониДоктор): {val}").format(val=bool(getattr(persistent, "_em_bugreport_icon_enabled", True))):
                    selected bool(getattr(persistent, "_em_bugreport_icon_enabled", True))
                    action Function(_em_toggle_setting, "bugreport_icon_enabled")
                    hovered tooltip.Action(em_t(u"ui.bug_icon_tt", u"Показывать кнопку быстрого снимка диагностики и логов на экране"))

            use em_divider(em_t(u"ui.div_media", u"Голос, Зрение и Инструменты"))

            hbox:
                style_prefix _chk_prefix
                textbutton em_t(u"ui.tools", u"Инструменты агента (файлы/поиск/заметки): {val}").format(val=bool(getattr(persistent, "_em_tools_enabled", True))):
                    selected bool(getattr(persistent, "_em_tools_enabled", True))
                    action Function(_em_toggle_setting, "tools_enabled")
                    hovered tooltip.Action(em_t(u"ui.tools_tt", u"Разрешить чтение файлов, веб-поиск и заметки Моники в безопасном режиме"))

            hbox:
                style_prefix _chk_prefix
                textbutton em_t(u"ui.voice", u"Голос Моники (TTS / Silent Mode): {val}").format(val=bool(getattr(persistent, "_em_voice_enabled", False))):
                    selected bool(getattr(persistent, "_em_voice_enabled", False))
                    action Function(mas_ai_toggle_silent_mode)
                    hovered tooltip.Action(em_t(u"ui.voice_tt", u"Включает озвучку реплик. При False активен тихий режим"))

            hbox:
                style_prefix _chk_prefix
                textbutton em_t(u"ui.wait_batch", u"Ждать всю пачку озвучки перед ответом: {val}").format(val=_wait_batch):
                    selected _wait_batch
                    action Function(mas_ai_cycle_tts_prefetch_mode)
                    hovered tooltip.Action(em_t(u"ui.wait_batch_tt", u"Дождаться генерации аудио для всех реплик ответа перед показом первой"))

            hbox:
                style_prefix _chk_prefix
                textbutton em_t(u"ui.vision_priv", u"Приватный режим зрения (скрыть экран): {val}").format(val=bool(getattr(persistent, "_em_vision_privacy", False))):
                    selected bool(getattr(persistent, "_em_vision_privacy", False))
                    action Function(mas_ai_toggle_vision_privacy)
                    hovered tooltip.Action(em_t(u"ui.vision_priv_tt", u"Мгновенно запрещает захват скриншотов и скрывает экран от VLM"))

            hbox:
                style_prefix _chk_prefix
                textbutton em_t(u"ui.vision_mon", u"Область захвата экрана: {val}").format(val=getattr(persistent, "_em_vision_monitor_mode", "primary")):
                    action Function(mas_ai_cycle_vision_monitor)
                    hovered tooltip.Action(em_t(u"ui.vision_mon_tt", u"Переключение между основным монитором (primary) и всеми экранами (all)"))

            if hasattr(store, "em_toggle_webcam_eyes"):
                hbox:
                    style_prefix _chk_prefix
                    textbutton em_t(u"ui.webcam", u"Глазки Моники (веб-камера): {val}").format(val=bool(getattr(persistent, "_mas_ai_webcam_eyes_enabled", False))):
                        selected bool(getattr(persistent, "_mas_ai_webcam_eyes_enabled", False))
                        action Function(store.em_toggle_webcam_eyes)
                        hovered tooltip.Action(em_t(u"ui.webcam_tt", u"Опциональное распознавание эмоций игрока по веб-камере (только в RAM)"))

            use em_divider(em_t(u"ui.div_games", u"Игры и Киновечер"))

            hbox:
                style_prefix _chk_prefix
                spacing 14
                textbutton em_t(u"ui.watch_start", u"Запустить Киновечер с Моникой"):
                    action [Hide("em_setting"), Function(_em_start_watch_together_from_settings)]
                    hovered tooltip.Action(em_t(u"ui.watch_start_tt", u"Добавить комнату совместного просмотра с Моникой в очередь событий"))
                textbutton em_t(u"ui.cinema_open", u"Открыть Кинозал (Web)"):
                    action Function(_em_open_cinema_dashboard)
                    hovered tooltip.Action(em_t(u"ui.cinema_open_tt", u"Открыть видеоплеер Кинозала в браузере"))

            hbox:
                style_prefix _chk_prefix
                textbutton em_t(u"ui.game_emptydesk", u"Перенос Моники в игры (emptydesk): {val}").format(val=bool(getattr(persistent, "_em_game_emptydesk_enabled", True))):
                    selected bool(getattr(persistent, "_em_game_emptydesk_enabled", True))
                    action Function(_em_toggle_setting, "game_emptydesk_enabled")
                    hovered tooltip.Action(em_t(u"ui.game_emptydesk_tt", u"Освобождать стол в MAS, пока Моника сопровождает тебя в другой игре"))

            hbox:
                style_prefix _chk_prefix
                textbutton em_t(u"ui.game_style", u"Стиль Моники в играх: {val}").format(val=getattr(persistent, "_em_game_style_mode", "meta")):
                    action Function(_em_cycle_game_style_mode)
                    hovered tooltip.Action(em_t(u"ui.game_style_tt", u"Переключить поведение компаньона: Мета-Моника (meta) или Погружение в лор (lore)"))

            if getattr(store, "_em_gp_in_emptydesk", False):
                hbox:
                    style_prefix _chk_prefix
                    textbutton em_t(u"ui.game_recall", u"Позвать Монику обратно из игры"):
                        action Function(_em_recall_monika_from_game)
                        hovered tooltip.Action(em_t(u"ui.game_recall_tt", u"Вернуть Монику обратно за парту в MAS"))

            use em_divider(em_t(u"ui.div_conn", u"Подключение и Интерфейсы"))

            hbox:
                style_prefix _chk_prefix
                textbutton em_t(u"ui.backend_srv", u"Сервер бэкенда: {val}").format(val=_backend_disp):
                    action Show("em_backend_url_input")
                    hovered tooltip.Action(em_t(u"ui.backend_srv_tt", u"Адрес сервера Agent Runtime (по умолчанию http://127.0.0.1:23333)"))

            hbox:
                style_prefix _chk_prefix
                textbutton em_t(u"ui.weather_city", u"Город для погоды: {val}").format(val=_city_disp):
                    action Show("em_location_input")
                    hovered tooltip.Action(em_t(u"ui.weather_city_tt", u"Город игрока для инструмента прогноза погоды"))

            hbox:
                style_prefix _chk_prefix
                textbutton em_t(u"ui.notifs_btn", u"Уведомления MAS (Toast / DND / Звук)"):
                    action Show("mas_ai_notifications_settings")
                    hovered tooltip.Action(em_t(u"ui.notifs_btn_tt", u"Настроить системные уведомления Windows и тихие часы"))

        use em_tooltip_bar(tooltip)

        hbox:
            xalign 0.5
            spacing 20
            style_prefix "confirm"
            textbutton em_t(u"ui.save_close", u"Сохранить и закрыть"):
                action [Function(renpy.save_persistent), Hide("em_setting")]
            textbutton _(u"Web Dashboard"):
                action Function(mas_ai_open_dashboard)

screen mas_ai_interval_select():
    modal True
    zorder 95
    use em_outer_frame(640, 340, 0.5, 0.5):
        text em_t(u"ui.interval_title", u"Выберите интервал тишины Моники:") style "confirm_prompt_text" xalign 0.5
        textbutton em_t(u"ui.interval_rec", u"10 - 30 минут (Рекомендуемый)") xalign 0.5 action [Function(em_set_persistent, "proactive_interval_min", 600), Function(em_set_persistent, "proactive_interval_max", 1800), Hide("mas_ai_interval_select")]
        textbutton em_t(u"ui.interval_rare", u"15 - 45 минут (Редкий)") xalign 0.5 action [Function(em_set_persistent, "proactive_interval_min", 900), Function(em_set_persistent, "proactive_interval_max", 2700), Hide("mas_ai_interval_select")]
        textbutton em_t(u"ui.interval_freq", u"5 - 15 минут (Частый)") xalign 0.5 action [Function(em_set_persistent, "proactive_interval_min", 300), Function(em_set_persistent, "proactive_interval_max", 900), Hide("mas_ai_interval_select")]
        hbox:
            xalign 0.5
            style_prefix "confirm"
            textbutton em_t(u"close", u"Закрыть") action Hide("mas_ai_interval_select")

screen em_location_input():
    default cur_city = _em_safe_str(getattr(persistent, "_em_geolocation", None) or getattr(persistent, "mas_geolocation", u""), 80)
    use em_confirm_dialog(em_t(u"ui.city_dialog_title", u"Город для прогноза погоды:"), ok_label=em_t(u"save", u"Сохранить"), cancel_label=em_t(u"cancel", u"Отмена"), ok_action=[Function(_em_set_weather_city, cur_city), Hide("em_location_input")], cancel_action=Hide("em_location_input")):
        input value ScreenVariableInputValue("cur_city") length 80

screen em_backend_url_input():
    default cur_url = _em_safe_str(em_backend_url(), 160)
    use em_confirm_dialog(em_t(u"ui.backend_dialog_title", u"URL бэкенда Emerald Mind:"), ok_label=em_t(u"save", u"Сохранить"), cancel_label=em_t(u"cancel", u"Отмена"), ok_action=[Function(_em_set_backend_url, cur_url), Hide("em_backend_url_input")], cancel_action=Hide("em_backend_url_input")):
        input value ScreenVariableInputValue("cur_url") length 160

screen em_input_screen(prompt, use_return_button=False, return_button_prompt=None, return_button_value="nevermind"):
    python:
        _pal = em_ui_palette()
        _expanded = bool(getattr(store, "_mas_ai_input_expanded", False))
        _box_h = 428 if _expanded else 146
        _vp_h = 376 if _expanded else 94
        _ret_lbl = return_button_prompt if (use_return_button and return_button_prompt is not None) else em_t(u"cancel", u"Отмена")
        _prompt_safe = mas_ai_prepare_for_renpy(prompt)

    timer 0.35 repeat True action Function(_em_input_tick, _update_screens=False)
    key "K_ESCAPE" action Function(store.mas_ai_input_action_esc)

    vbox:
        xsize 816
        xalign 0.5
        yalign 0.99
        spacing 3

        frame:
            background Frame(_pal["namebox_bg"], 5, 5, 5, 2)
            xsize 816
            xpadding 16
            ypadding 6
            vbox:
                xfill True
                spacing 3
                text _prompt_safe size 16 color _pal["text_color"]
                if getattr(store, "_mas_ai_quick_replies", None):
                    hbox:
                        box_wrap True
                        spacing 8
                        for _qr in store._mas_ai_quick_replies[:3]:
                            textbutton mas_ai_prepare_for_renpy(_qr):
                                style _pal["btn_style"]
                                action Function(store.mas_ai_input_action_quick_reply, _qr)

        frame:
            background Frame(_pal["textbox_bg"], 24, 24)
            xsize 816
            ysize _box_h
            xpadding 20
            ypadding 10
            vbox:
                xfill True
                yfill True
                spacing 4
                hbox:
                    xfill True
                    ysize _vp_h
                    spacing 4
                    viewport id "mas_ai_input_viewport":
                        xsize 754
                        ysize _vp_h
                        child_size (744, None)
                        yadjustment store._mas_ai_input_yadj
                        mousewheel True
                        draggable True
                        input id "input" style "mas_ai_reply_input" color _pal["text_color"]
                    vbar value YScrollValue("mas_ai_input_viewport") ysize _vp_h style _pal["vbar_style"]
                hbox:
                    xalign 0.5
                    spacing 8
                    textbutton em_t(u"ui.input_send", u"Отправить") action Function(store.mas_ai_input_action_submit)
                    textbutton _ret_lbl action Function(store.mas_ai_input_action_cancel, return_button_value)
                    textbutton em_t(u"ui.input_paste", u"Вставить") action Function(store.mas_ai_input_action_paste)
                    textbutton em_t(u"ui.input_clear", u"Очистить") action Function(store.mas_ai_input_action_clear)
                    textbutton (em_t(u"ui.input_collapse", u"Свернуть") if _expanded else em_t(u"ui.input_expand", u"Развернуть")) action Function(store.mas_ai_input_action_toggle_expand)

screen mas_ai_idle_chat_button():
    zorder 50
    style_prefix "hkb"
    if renpy.get_screen("hkb_overlay"):
        if store.hkb_button.talk_enabled:
            timer 0.6 repeat True action Function(mas_ai_tick_voice_inbox, _update_screens=False)
        vbox:
            xpos 0.05
            yanchor 1.0
            ypos 545
            if store.hkb_button.talk_enabled:
                textbutton em_t(u"ui.ai_chat_btn", u"AI Чат") action Function(_em_open_spaceroom_chat_btn)
            else:
                textbutton em_t(u"ui.ai_chat_btn", u"AI Чат")
