# -*- coding: utf-8 -*-
# Project Emerald Mind - Native MAS Wardrobe & Embodiment Triggers (Apache License 2.0)
# Written from scratch on native MAS APIs. Strictly Python 2.7.10 / Ren'Py 6.99 compatible.

label em_trigger_change_clothes(outfit_name=None):
    if outfit_name == "mas_pick_a_clothes" or not outfit_name:
        if renpy.has_label("monika_clothes_select"):
            if (not hasattr(store, "mas_isUnlockedEVL")) or store.mas_isUnlockedEVL("monika_clothes_select"):
                call monika_clothes_select
        return

    python:
        _em_outfit = store.mas_sprites.get_sprite(
            store.mas_sprites.SP_CLOTHES,
            outfit_name
        )
        _em_can_wear = (_em_outfit is not None and store.mas_SELisUnlocked(_em_outfit))

    if _em_can_wear:
        call mas_transition_to_emptydesk
        python:
            renpy.pause(0.8, hard=True)
            store.monika_chr.change_clothes(_em_outfit, by_user=True, outfit_mode=True)
            renpy.pause(1.2, hard=True)
        call mas_transition_from_emptydesk("monika 1eua")
    return


label em_trigger_change_hair(outfit_name=None):
    if outfit_name == "mas_pick_a_clothes" or not outfit_name:
        if renpy.has_label("monika_hair_select"):
            if (not hasattr(store, "mas_isUnlockedEVL")) or store.mas_isUnlockedEVL("monika_hair_select"):
                call monika_hair_select
        return

    python:
        _em_hair = store.mas_sprites.get_sprite(
            store.mas_sprites.SP_HAIR,
            outfit_name
        )
        _em_can_wear = (_em_hair is not None and store.mas_SELisUnlocked(_em_hair))

    if _em_can_wear:
        call mas_transition_to_emptydesk
        python:
            renpy.pause(0.8, hard=True)
            store.monika_chr.change_hair(_em_hair, by_user=True)
            renpy.pause(1.2, hard=True)
        call mas_transition_from_emptydesk("monika 1eua")
    return


label em_trigger_change_acs(outfit_name=None):
    if not outfit_name or outfit_name == "mas_pick_a_clothes":
        return

    python:
        _em_acs = store.mas_sprites.get_sprite(
            store.mas_sprites.SP_ACS,
            outfit_name
        )
        _em_can_wear = (_em_acs is not None and store.mas_SELisUnlocked(_em_acs))

    if _em_can_wear:
        call mas_transition_to_emptydesk
        python:
            renpy.pause(0.8, hard=True)
            store.monika_chr.wear_acs(_em_acs)
            renpy.pause(1.2, hard=True)
        call mas_transition_from_emptydesk("monika 1eua")
    return


label em_trigger_unwear_acs(outfit_obj=None):
    python:
        _em_rm_obj = outfit_obj
        if isinstance(_em_rm_obj, basestring):
            _em_rm_obj = store.mas_sprites.get_sprite(
                store.mas_sprites.SP_ACS,
                _em_rm_obj
            )
    if _em_rm_obj is None:
        return

    call mas_transition_to_emptydesk
    python:
        renpy.pause(0.8, hard=True)
        store.monika_chr.remove_acs(_em_rm_obj)
        renpy.pause(1.2, hard=True)
    call mas_transition_from_emptydesk("monika 1eua")
    return
