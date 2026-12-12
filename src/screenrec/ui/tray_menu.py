from screenrec.qt.QtWidgets import QMenu, QSystemTrayIcon


def create_tray(parent, icon, start_action, stop_action, cut_action, show_action, exit_action):
    tray = QSystemTrayIcon(icon, parent)
    tray.setToolTip(parent.translator.tr("tray.ready"))
    menu = QMenu()
    menu.addAction(start_action)
    menu.addAction(stop_action)
    menu.addAction(cut_action)
    menu.addSeparator()
    menu.addAction(show_action)
    menu.addAction(exit_action)
    tray.setContextMenu(menu)
    return tray, menu
