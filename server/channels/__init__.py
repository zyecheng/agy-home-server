# Copyright (c) 2026 zyecheng
# SPDX-License-Identifier: BSD-3-Clause

"""Channel/UI adapter seam isolating platform-specific UI mechanics from the core DAG kernel."""

from .telegram_adapter import CoreDeliveryEvent, TelegramChannelAdapter, TopicHandle

__all__ = ["CoreDeliveryEvent", "TelegramChannelAdapter", "TopicHandle"]
