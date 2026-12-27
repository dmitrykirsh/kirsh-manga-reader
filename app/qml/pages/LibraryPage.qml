import QtQuick 2.15
import QtQuick.Controls.Basic 2.15 as C
import KirshUi 1.0
import "../"
import "../MenuModels.js" as Menus

// Экран «Библиотека» и три производных вкладки. Заголовок — единственное место с Unbounded.
Item {
    id: page
    property var hub
    property alias search: searchField
    readonly property bool narrow: width < 610
    readonly property int filterCount: (backend.libraryStatus !== "all" ? 1 : 0) + (backend.libraryRating >= 0 ? 1 : 0)
    readonly property bool customized: filterCount > 0 || backend.librarySort !== "name"
    readonly property var sortChoices: [
        { key: "name", text: "От А до Я" }, { key: "name_desc", text: "От Я до А" },
        { key: "rating", text: "По оценке" }, { key: "progress", text: "По прогрессу" },
        { key: "recent", text: "Недавно читал" }, { key: "modified", text: "Сначала новые" }
    ]
    readonly property string sortLabel: {
        for (var i = 0; i < sortChoices.length; i++)
            if (sortChoices[i].key === backend.librarySort) return sortChoices[i].text
        return ""
    }

    function focusSearch() { searchField.focusInput() }
    focus: true
    Component.onCompleted: forceActiveFocus()

    // ---------------------------------------------------------------- шапка
    Item {
        id: header
        x: Theme.s6
        y: Theme.s5
        width: parent.width - Theme.s6 * 2
        height: page.narrow ? 108 : 56

        IconButton {
            id: upBtn
            visible: backend.canGoUp
            y: (56 - height) / 2
            icon: "back"
            tip: "На уровень вверх"
            onClicked: backend.goUp()
        }
        Column {
            x: upBtn.visible ? upBtn.width + Theme.s3 : 0
            y: (56 - height) / 2
            width: Math.max(0, parent.width - x - (page.narrow ? 0 : controls.width + Theme.s4))
            spacing: 2
            Text {
                width: parent.width
                text: backend.title
                elide: Text.ElideRight
                color: Theme.text
                font.family: Theme.displayFont
                font.pixelSize: 24
                font.weight: Font.DemiBold
                lineHeight: 1.1
                Accessible.role: Accessible.Heading
            }
            Text {
                width: parent.width
                elide: Text.ElideRight
                text: {
                    if (!backend.libraryTotal) return ""
                    var filtered = page.filterCount || searchField.text.trim().length
                    var count = filtered ? "Показано " + grid.count + " из " + backend.libraryTotal
                                         : grid.count + " " + plural(grid.count)
                    return count + (backend.librarySort === "name" ? "" : "  ·  " + page.sortLabel)
                }
                color: Theme.textDim
                font.family: Theme.uiFont
                font.pixelSize: Theme.fsSmall
                function plural(n) {
                    var m = n % 10, h = n % 100
                    if (m === 1 && h !== 11) return "тайтл"
                    if (m >= 2 && m <= 4 && (h < 12 || h > 14)) return "тайтла"
                    return "тайтлов"
                }
            }
        }
        Row {
            id: controls
            anchors.right: parent.right
            y: page.narrow ? parent.height - height : (parent.height - height) / 2
            spacing: Theme.s3
            Row {
                spacing: Theme.s2
                anchors.verticalCenter: parent.verticalCenter
                visible: page.width >= 1060
                Icon { anchors.verticalCenter: parent.verticalCenter; name: "image"; size: 18; color: Theme.textDim }
                AppSlider {
                    width: 120
                    label: "Размер обложек"
                    from: 150; to: 350; stepSize: 10
                    value: backend.cardWidth
                    onMoved: (v) => backend.setCardWidth(v)
                }
            }
            AppButton {
                id: filterButton
                objectName: "libraryOptionsButton"
                icon: "settings"
                text: "Фильтры" + (page.filterCount ? " · " + page.filterCount : "")
                checked: page.customized || options.opened
                Accessible.name: "Сортировка и фильтры. " + page.sortLabel + ". Фильтров: " + page.filterCount
                onClicked: options.open()
            }
            SearchField {
                id: searchField
                objectName: "librarySearch"
                width: page.narrow ? Math.max(100, header.width - filterButton.width - controls.spacing)
                                   : page.width > 1060 ? 280 : (page.width > 780 ? 240 : 188)
                placeholder: width < 215 ? "Поиск" : "Поиск по названию"
                onTextChanged: backend.setSearch(text)
                onEscaped: grid.forceActiveFocus()
            }
        }
    }

    // ------------------------------------------------------- сортировка и фильтры
    component SectionTitle: Text {
        color: Theme.text
        font.family: Theme.uiFont
        font.pixelSize: Theme.fsBody
        font.weight: Font.DemiBold
    }

    component ChoiceGrid: Grid {
        id: choices
        required property var items
        required property string selected
        signal chosen(string key)
        width: parent.width
        columns: 3
        spacing: Theme.s2
        Repeater {
            model: choices.items
            delegate: AppButton {
                required property var modelData
                objectName: "libraryChoice_" + modelData.key
                width: (choices.width - 2 * choices.spacing) / 3
                text: modelData.text
                compact: true
                checked: choices.selected === modelData.key
                Accessible.checkable: true
                Accessible.checked: checked
                onClicked: choices.chosen(modelData.key)
            }
        }
    }

    C.Popup {
        id: options
        objectName: "libraryOptionsPopup"
        parent: C.Overlay.overlay
        width: Math.min(392, parent ? parent.width - Theme.s4 : 392)
        padding: Theme.s4
        margins: Theme.s2
        modal: true
        dim: false
        focus: true
        closePolicy: C.Popup.CloseOnEscape | C.Popup.CloseOnPressOutside
        onOpenedChanged: PopupTracker.openCount += opened ? 1 : -1
        onAboutToShow: {
            var anchor = filterButton.mapToItem(parent, filterButton.width, filterButton.height)
            x = Math.max(Theme.s2, anchor.x - width)
            y = anchor.y + Theme.s2
        }
        background: Rectangle {
            color: Theme.elevated
            radius: Theme.rMd
            border.color: Theme.controlBorder
        }
        contentItem: Column {
            spacing: Theme.s4
            Column {
                width: parent.width
                spacing: Theme.s2
                SectionTitle { text: "Сортировка" }
                ChoiceGrid {
                    items: page.sortChoices
                    selected: backend.librarySort
                    onChosen: (key) => backend.setLibraryOptions(key, backend.libraryStatus, backend.libraryRating)
                }
                Text {
                    visible: backend.librarySort === "modified"
                    text: "По дате изменения файла или папки"
                    font.family: Theme.uiFont
                    font.pixelSize: Theme.fsCaption
                    color: Theme.textDim
                }
            }
            Column {
                width: parent.width
                spacing: Theme.s2
                SectionTitle { text: "Статус" }
                ChoiceGrid {
                    items: [{ key: "all", text: "Любой" }].concat(Menus.STATUSES)
                    selected: backend.libraryStatus
                    onChosen: (key) => backend.setLibraryOptions(backend.librarySort, key, backend.libraryRating)
                }
            }
            Column {
                width: parent.width
                spacing: Theme.s2
                SectionTitle { text: "Моя оценка" }
                Row {
                    id: ratings
                    width: parent.width
                    spacing: Theme.s1
                    Repeater {
                        model: [-1, 0, 1, 2, 3, 4, 5]
                        delegate: AppButton {
                            required property int modelData
                            objectName: "libraryRating_" + modelData
                            compact: true
                            width: (ratings.width - 6 * ratings.spacing) / 8 * (modelData < 0 ? 1.75 : modelData === 0 ? 1.25 : 1)
                            text: modelData < 0 ? "Любая" : modelData === 0 ? "Нет" : String(modelData)
                            checked: backend.libraryRating === modelData
                            Accessible.name: modelData < 0 ? "Любая оценка" : modelData === 0 ? "Без оценки" : modelData + " из 5"
                            Accessible.checkable: true
                            Accessible.checked: checked
                            onClicked: backend.setLibraryOptions(backend.librarySort, backend.libraryStatus, modelData)
                        }
                    }
                }
            }
            Rectangle { width: parent.width; height: 1; color: Theme.hairline }
            Item {
                width: parent.width
                height: Theme.hit
                AppButton {
                    objectName: "libraryReset"
                    text: "Сбросить"
                    variant: "ghost"
                    enabled: page.customized
                    onClicked: backend.setLibraryOptions("name", "all", -1)
                }
                AppButton {
                    objectName: "libraryOptionsDone"
                    anchors.right: parent.right
                    text: "Готово · " + grid.count
                    variant: "primary"
                    onClicked: options.close()
                }
            }
        }
    }

    // ------------------------------------------------------------- сетка
    GridView {
        id: grid
        x: Theme.s6 - 12
        y: header.y + header.height + Theme.s4
        width: parent.width - Theme.s6 * 2 + 24
        height: parent.height - y
        clip: true
        model: backend.library
        visible: backend.emptyKind === ""
        boundsBehavior: Flickable.StopAtBounds
        readonly property int cols: Math.max(1, Math.floor((width - 24) / (backend.cardWidth + 24)))
        cellWidth: Math.floor((width - 12) / cols)
        cellHeight: Math.round((cellWidth - 24) * 1.42) + 76 + 4
        cacheBuffer: 600
        activeFocusOnTab: true
        C.ScrollBar.vertical: AppScrollBar {}
        DragScroll { flick: grid }

        opacity: backend.loading ? 0.5 : 1
        Behavior on opacity { NumberAnimation { duration: Motion.fade } }

        delegate: Item {
            id: cell
            required property int index
            required property string kind
            required property string path
            required property string name
            required property string cover
            required property real progress
            required property string status
            required property string statusLabel
            required property int rating
            width: grid.cellWidth
            height: grid.cellHeight
            MangaCard {
                x: 12
                width: parent.width - 24
                kind: cell.kind
                name: cell.name
                cover: cell.cover
                progress: cell.progress
                status: cell.status
                statusLabel: cell.statusLabel
                rating: cell.rating
                dpr: Screen.devicePixelRatio
                onOpened: backend.openEntry(cell.index)
                onMenuRequested: (mx, my) => page.openMenu(this, cell, mx, my)
            }
        }
    }

    // ------------------------------------------------- пустые состояния
    EmptyState {
        anchors.centerIn: parent
        visible: backend.emptyKind === "noRoot"
        icon: "folder"
        title: "Выберите папку с мангой"
        description: "Kirsh Manga Reader читает архивы CBZ, CBR, ZIP, RAR и папки с картинками. Укажите папку, где они лежат."
        actionText: "Выбрать папку"
        actionIcon: "folder"
        onAction: backend.pickRoot()
    }
    EmptyState {
        anchors.centerIn: parent
        visible: backend.emptyKind === "emptyFolder"
        icon: "folder"
        title: "В этой папке пока пусто"
        description: "Добавьте сюда архивы или папки с картинками либо скачайте мангу по ссылке."
        actionText: "Скачать мангу"
        actionIcon: "download"
        onAction: page.hub.openDownload()
    }
    EmptyState {
        anchors.centerIn: parent
        visible: backend.emptyKind === "emptyTab"
        icon: backend.tab === 1 ? "continue" : backend.tab === 2 ? "done" : "planned"
        title: backend.tab === 1 ? "Нет начатых манг" : backend.tab === 2 ? "Пока ничего не прочитано" : "Список планов пуст"
        description: backend.tab === 1 ? "Начните читать любую мангу — она появится здесь, чтобы вернуться к ней одним щелчком."
            : backend.tab === 2 ? "Дочитанные до конца манги собираются здесь."
            : "Откройте мангу и выберите статус «В планах» — она появится в этом списке."
        actionText: "Открыть библиотеку"
        actionIcon: "library"
        onAction: backend.setTab(0)
    }
    EmptyState {
        anchors.centerIn: parent
        visible: backend.emptyKind === "noResults"
        objectName: "libraryNoResults"
        icon: "search"
        title: "Ничего не найдено"
        description: page.filterCount ? "Попробуйте другой статус или оценку."
                                      : "Проверьте написание или поищите по части названия."
        actionText: page.filterCount ? (searchField.text.trim() ? "Сбросить поиск и фильтры" : "Сбросить фильтры") : "Сбросить поиск"
        onAction: {
            searchField.text = ""
            backend.setLibraryOptions(backend.librarySort, "all", -1)
            searchField.focusInput()
        }
    }

    // --------------------------------------------------- контекстное меню
    property var menuEntry: null
    property string menuLevel: "root"
    ContextMenu {
        id: cardMenu
        model: {
            var e = page.menuEntry
            if (!e) return []
            if (page.menuLevel === "status") return Menus.statusList(e.status)
            if (page.menuLevel === "rating") return Menus.ratingList(e.rating)
            return Menus.root(e.status, e.rating, e.kind === "folder")
        }
        onClosed: page.menuLevel = "root"
        onTriggered: (item) => {
            var a = item.action
            if (a.indexOf("level:") === 0) { page.menuLevel = a.substring(6); return }
            var e = page.menuEntry
            if (a === "cover") page.hub.openCover(e.path)
            else if (a === "rename") page.hub.prompt("Переименовать", "Введите новое имя. Расширение файла сохранится.",
                                                     "Название", "", nameOf(e), "Переименовать", function (v) { backend.renameItem(e.path, v) })
            else if (a === "delete") page.hub.confirm("Удалить с устройства?",
                                                     "«" + e.name + "» будет удалено без возможности восстановления.\n" + e.path,
                                                     "Удалить", true, function () { backend.deleteItem(e.path) })
            else backend.itemAction(a, e.path)
        }
    }
    function nameOf(e) {
        var n = e.name
        return n
    }
    function openMenu(card, cell, mx, my) {
        page.menuEntry = { path: cell.path, name: cell.name, kind: cell.kind, status: cell.status, rating: cell.rating }
        page.menuLevel = "root"
        cardMenu.openAt(card, mx, my)
    }
}
