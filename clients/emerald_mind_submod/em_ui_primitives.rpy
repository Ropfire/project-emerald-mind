# -*- coding: utf-8 -*-
# Project Emerald Mind - Native MAS Day/Night UI Primitives
# Strictly Python 2.7.10 / Ren'Py 6.99 compatible (UTF-8 without BOM).

init -10 python:
    def em_ui_is_dark():
        """Return True when MAS dark mode is active."""
        try:
            mg = getattr(store, "mas_globals", None)
            if mg is not None and getattr(mg, "dark_mode", None) is not None:
                return bool(mg.dark_mode)
            fn = getattr(store, "mas_isNightNow", None)
            if callable(fn) and getattr(persistent, "_mas_dark_mode_enabled", None) is None:
                return bool(fn())
        except Exception:
            pass
        return bool(getattr(persistent, "_mas_dark_mode_enabled", False))

    def em_ui_palette():
        """Return native MAS day/night color and texture dictionary."""
        if em_ui_is_dark():
            return {
                "is_dark": True,
                "frame_bg": Frame("gui/frame_d.png", 12, 12) if renpy.loadable("gui/frame_d.png") else Solid("#1f101af0"),
                "textbox_bg": "gui/textbox_d.png",
                "namebox_bg": "gui/namebox_d.png",
                "vbar_style": "vscrollbar_dark",
                "bar_tex": "gui/scrollbar/horizontal_poem_bar_d.png",
                "text_color": "#ffffff",
                "muted_color": "#d8b4c8",
                "accent_color": "#ff80b7",
                "field_bg": "#14050d66",
                "btn_style": "em_ui_btn_dark",
                "check_prefix": "em_check_dark",
            }
        return {
            "is_dark": False,
            "frame_bg": Frame("gui/frame.png", 12, 12) if renpy.loadable("gui/frame.png") else Solid("#ffeaf4f2"),
            "textbox_bg": "gui/textbox.png",
            "namebox_bg": "gui/namebox.png",
            "vbar_style": "vscrollbar",
            "bar_tex": "gui/scrollbar/horizontal_poem_bar.png" if renpy.loadable("gui/scrollbar/horizontal_poem_bar.png") else "gui/scrollbar/horizontal_poem_bar_d.png",
            "text_color": "#3a1b2a",
            "muted_color": "#6b3850",
            "accent_color": "#b52d6b",
            "field_bg": "#ffffff55",
            "btn_style": "em_ui_btn",
            "check_prefix": "em_check",
        }

init -1:
    style em_panel_frame is confirm_frame:
        padding (22, 18)

    style em_panel_frame_dark is confirm_frame_dark:
        padding (22, 18)

    style em_section_label is pref_label_text:
        size 22
        xalign 0.5

    style em_section_label_dark is pref_label_text_dark:
        size 22
        xalign 0.5

    style em_ui_btn is confirm_button:
        padding (12, 6)

    style em_ui_btn_dark is confirm_button:
        padding (12, 6)

    style em_ui_btn_text is confirm_button_text:
        size 20

    style em_ui_btn_text_dark is confirm_button_text:
        size 20
        color "#ffd9e8"
        hover_color "#ff80b7"

    style em_check_button is check_button:
        padding (28, 4, 4, 4)

    style em_check_dark_button is check_button_dark:
        padding (28, 4, 4, 4)

    style em_check_button_text is check_button_text:
        size 20

    style em_check_dark_button_text is check_button_text_dark:
        size 20

    style em_tooltip_text is main_menu_version:
        size 18
        text_align 0.5

screen em_outer_frame(w=1040, h=600, x=0.5, y=0.5):
    python:
        _pal = em_ui_palette()
        _frame_style = "em_panel_frame_dark" if _pal["is_dark"] else "em_panel_frame"

    frame:
        style _frame_style
        xsize w
        ymaximum h
        xalign x
        yalign y
        vbox:
            xfill True
            spacing 8
            transclude

screen em_inner_viewport(w=1000, h=480):
    python:
        _pal = em_ui_palette()

    hbox:
        xfill True
        ysize h
        spacing 6
        viewport id "em_settings_vp":
            xsize w - 36
            ysize h
            scrollbars None
            mousewheel True
            draggable True
            vbox:
                xsize w - 48
                spacing 6
                transclude
        vbar value YScrollValue("em_settings_vp"):
            ysize h
            style _pal["vbar_style"]

screen em_divider(title_text=u""):
    python:
        _pal = em_ui_palette()
        _lbl_style = "em_section_label_dark" if _pal["is_dark"] else "em_section_label"
        _bar_tex = _pal["bar_tex"]

    hbox:
        xfill True
        ysize 44
        spacing 10
        if renpy.loadable(_bar_tex):
            add Transform(_bar_tex, size=(220, 18)) yalign 0.5
        else:
            add Solid(_pal["accent_color"], xysize=(220, 2)) yalign 0.5
        if title_text:
            text title_text:
                style _lbl_style
                yalign 0.5
        if renpy.loadable(_bar_tex):
            add Transform(_bar_tex, size=(220, 18)) yalign 0.5
        else:
            add Solid(_pal["accent_color"], xysize=(220, 2)) yalign 0.5

screen em_tooltip_bar(tooltip_obj=None):
    python:
        _pal = em_ui_palette()
        _tt_val = getattr(tooltip_obj, "value", u"") if tooltip_obj is not None else u""
        _tt_safe = store.mas_ai_prepare_for_renpy(_tt_val) if (_tt_val and hasattr(store, "mas_ai_prepare_for_renpy")) else u""

    if _tt_safe:
        frame:
            background _pal["field_bg"]
            xfill True
            xpadding 14
            ypadding 6
            text _tt_safe:
                style "em_tooltip_text"
                color _pal["text_color"]
                xalign 0.5

screen em_confirm_dialog(title_text, body_text=u"", ok_label=u"OK", cancel_label=None, ok_action=None, cancel_action=None):
    modal True
    zorder 98
    python:
        _pal = em_ui_palette()
        _frame_style = "em_panel_frame_dark" if _pal["is_dark"] else "em_panel_frame"
        _safe_title = store.mas_ai_prepare_for_renpy(title_text) if hasattr(store, "mas_ai_prepare_for_renpy") else unicode(title_text or u"")
        _safe_body = store.mas_ai_prepare_for_renpy(body_text) if hasattr(store, "mas_ai_prepare_for_renpy") else unicode(body_text or u"")
        _cancel_lbl = em_t(u"cancel", u"Отмена") if cancel_label is None else cancel_label

    frame:
        style _frame_style
        xsize 640
        xalign 0.5
        yalign 0.5
        vbox:
            xfill True
            spacing 12
            if _safe_title:
                text _safe_title:
                    style "confirm_prompt_text"
                    xalign 0.5
            if _safe_body:
                text _safe_body:
                    color _pal["text_color"]
                    size 20
                    xalign 0.5
            transclude
            hbox:
                xalign 0.5
                spacing 24
                style_prefix "confirm"
                if ok_action is not None:
                    textbutton ok_label action ok_action
                if cancel_action is not None:
                    textbutton _cancel_lbl action cancel_action
