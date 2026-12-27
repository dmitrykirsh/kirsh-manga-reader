import QtQuick 2.15
import QtQuick.Controls.Basic 2.15 as C
import KirshUi 1.0

Modal {
    id: root
    objectName: "downloadDialog"
    readonly property var dl: backend.downloads
    readonly property var siteValues: dl.siteList()
    readonly property var siteLabels: ["MangaLib", "Com-X", "ReadManga", "MangaHub", "MangaBuff"]
    property int siteIndex: 0
    readonly property string site: siteValues[siteIndex]
    readonly property bool isGroup: site.indexOf("ReadManga") >= 0
    readonly property var groupHosts: dl.domainList()
    property int groupIndex: 0
    readonly property string domain: isGroup
        ? (linkValid ? dl.groupDomain(detectedDomain) : (groupHosts[groupIndex] || ""))
        : (linkValid ? detectedDomain : "")
    property string detectedDomain: ""
    property string formatValue: "CBZ (архив)"
    readonly property var formatValues: ["CBZ (архив)", "Папки с картинками", "EPUB", "PDF"]
    // Высота, сверх которой форма прокручивается (окно приложения бывает всего 620 px).
    readonly property real maxBodyHeight: parent ? Math.max(240, parent.height - Theme.s6 * 2 - 190) : 640
    property string detectedHint: ""
    property string detectedSite: ""
    readonly property bool linkValid: detectedSite === site
    property string previousClipboard: ""
    property bool showingQueue: false
    readonly property int waiting: dl.queueItems.filter(job => !job.error).length
    readonly property int failedCount: dl.queueItems.length - waiting
    readonly property bool hasQueue: dl.running || dl.queuePaused || dl.queueItems.length > 0

    // ---- выбор глав
    readonly property var chapterModes: ["all", "one", "range", "pick"]
    property string chapterMode: "all"
    property var picked: ({})            // ключ главы -> true
    readonly property int pickedCount: Object.keys(picked).length
    property int lastPicked: -1          // для выделения диапазона с Shift
    readonly property var chapters: dl.chapterList
    readonly property bool listFresh: dl.chapterListUrl !== "" && dl.chapterListUrl === urlField.text.trim()

    function loadChapters() {
        picked = ({})
        lastPicked = -1
        dl.loadChapters(site, urlField.text)
    }
    function revealChapters() {
        if (chapterMode === "all" || !opened || showingQueue) return
        form.forceLayout()
        scroll.contentY = Math.max(0, Math.min(chapterSection.y, scroll.contentHeight - scroll.height))
    }
    function setAll(on) {
        var p = {}
        if (on) for (var i = 0; i < chapters.length; i++) p[chapters[i].key] = true
        picked = p
        lastPicked = -1
    }
    // Клик — отметить/снять главу; Shift+клик — то же для всех глав от предыдущего клика.
    function toggleChapter(index, shift) {
        var p = Object.assign({}, picked)
        var on = !p[chapters[index].key]
        var from = (shift && lastPicked >= 0) ? Math.min(lastPicked, index) : index
        var to = (shift && lastPicked >= 0) ? Math.max(lastPicked, index) : index
        for (var i = from; i <= to; i++) {
            if (on) p[chapters[i].key] = true
            else delete p[chapters[i].key]
        }
        picked = p
        lastPicked = index
    }
    function selection() {
        var keys = []
        if (chapterMode === "pick")
            for (var i = 0; i < chapters.length; i++) if (picked[chapters[i].key]) keys.push(chapters[i].key)
        return { mode: chapterMode, one: oneField.text, from: fromField.text, to: toField.text, keys: keys }
    }

    title: showingQueue ? "Очередь загрузок" : (hasQueue ? "Добавить загрузку" : "Скачать мангу")
    subtitle: showingQueue
        ? "Можно скрыть окно. После выхода из приложения очередь не сохраняется."
        : "Найдите мангу по названию или вставьте ссылку."
    panelWidth: 760

    function showForm() {
        showingQueue = false
        // Если в буфере обмена лежит ссылка на поддерживаемый сайт — подставляем её сразу.
        scroll.contentY = 0
        var link = dl.clipboardLink()
        if (link !== "" && (urlField.text.trim() === "" || link !== previousClipboard)) {
            urlField.text = link
            detectedHint = "Ссылка из буфера обмена · " + siteLabels[siteIndex]
        }
        previousClipboard = link
        dl.checkAuth(site, domain)
        if (urlField.text.trim() === "") searchField.focusInput()
        else urlField.focusInput()
    }
    onOpened: {
        if (hasQueue) showingQueue = true
        else showForm()
    }
    onSiteChanged: dl.checkAuth(site, domain)
    onDomainChanged: dl.checkAuth(site, domain)

    function pick(item) {
        urlField.text = item.url
        detectedHint = "«" + item.title + "» · " + item.siteLabel
        Qt.callLater(function() {
            form.forceLayout()
            scroll.contentY = Math.min(urlField.y, Math.max(0, scroll.contentHeight - scroll.height))
            if (root.chapterMode === "pick" && !root.listFresh && root.linkValid)
                root.loadChapters()
        })
    }

    Connections {
        target: root.dl
        function onChapterListBusyChanged() {
            if (!root.dl.chapterListBusy && root.site === "MangaHub.ru")
                root.dl.checkAuth(root.site, root.domain)
        }
        function onSearchBusyChanged() {
            if (!root.dl.searchBusy && root.site === "MangaHub.ru")
                root.dl.checkAuth(root.site, root.domain)
        }
        function onChapterListChanged() {
            if (root.chapterMode === "pick" && root.chapters.length > 0)
                Qt.callLater(root.revealChapters)
        }
        function onRunningChanged() {
            if (root.dl.running && !root.dl.currentJob.name) root.showingQueue = true
            // Не закрываем форму, если во время загрузки готовится ещё одна.
            if (!root.dl.running && root.showingQueue && !root.hasQueue) root.close()
        }
    }

    // ------------------------------------------------ форма
    Flickable {
        id: scroll
        visible: !root.showingQueue
        width: parent.width
        height: visible ? Math.min(form.implicitHeight, root.maxBodyHeight) : 0
        contentWidth: width
        contentHeight: form.implicitHeight
        clip: true
        boundsBehavior: Flickable.StopAtBounds
        C.ScrollBar.vertical: AppScrollBar {}
        DragScroll { flick: scroll }

        Column {
            id: form
            width: scroll.width - (implicitHeight > root.maxBodyHeight ? Theme.s4 : 0)
            spacing: Theme.s4
            bottomPadding: Theme.s2

            // поиск по сайтам
            Column {
                width: parent.width
                spacing: Theme.s2
                Text { text: "Поиск по сайтам"; color: Theme.text; font.family: Theme.uiFont; font.pixelSize: Theme.fsSmall; font.weight: Font.DemiBold }
                Row {
                    width: parent.width
                    spacing: Theme.s2
                    SearchField {
                        id: searchField
                        width: parent.width - findBtn.width - Theme.s2
                        placeholder: "Название манги"
                        onAccepted: if (!root.dl.searchBusy) root.dl.search(text)
                        onTextChanged: if (!text.trim()) root.dl.clearSearch()
                    }
                    AppButton {
                        id: findBtn
                        text: "Найти"
                        icon: "search"
                        busy: root.dl.searchBusy
                        enabled: searchField.text.trim().length >= 2
                        onClicked: root.dl.search(searchField.text)
                    }
                }
                Row {
                    visible: root.dl.searchNote !== ""
                    width: parent.width
                    Text {
                        width: parent.width - (arrows.visible ? arrows.width : 0)
                        anchors.verticalCenter: parent.verticalCenter
                        text: root.dl.searchNote
                        wrapMode: Text.WordWrap
                        color: Theme.textDim
                        font.family: Theme.uiFont
                        font.pixelSize: Theme.fsCaption
                    }
                    Row {
                        id: arrows
                        visible: results.contentWidth > results.width
                        IconButton {
                            width: 32; height: 28
                            icon: "chevron-left"; tip: "Предыдущие результаты"
                            enabled: !results.atXBeginning
                            onClicked: results.step(-1)
                        }
                        IconButton {
                            width: 32; height: 28
                            icon: "chevron-right"; tip: "Следующие результаты"
                            enabled: !results.atXEnd
                            onClicked: results.step(1)
                        }
                    }
                }
                ListView {
                    id: results
                    visible: count > 0
                    width: parent.width
                    height: 236
                    orientation: ListView.Horizontal
                    spacing: Theme.s3
                    clip: true
                    boundsBehavior: Flickable.StopAtBounds
                    model: root.dl.searchResults
                    function step(direction) {
                        var page = Math.max(1, Math.floor(width / (120 + spacing)))
                        contentX = Math.max(0, Math.min(contentWidth - width, contentX + direction * page * (120 + spacing)))
                    }
                    DragScroll { flick: results }
                    delegate: Item {
                        id: card
                        required property var modelData
                        readonly property bool selected: urlField.text.trim() === modelData.url
                        width: 120
                        height: results.height
                        Accessible.role: Accessible.Button
                        Accessible.name: modelData.title + ", " + modelData.siteLabel
                        Accessible.onPressAction: root.pick(modelData)
                        C.ToolTip.visible: hover.hovered
                        C.ToolTip.delay: 450
                        C.ToolTip.text: modelData.title

                        RoundedImage {
                            id: cover
                            width: parent.width
                            height: 170
                            radius: Theme.rMd
                            source: card.modelData.cover
                            sourceSize: Qt.size(240, 340)
                        }
                        Rectangle {   // рамка наведения/выбора
                            anchors.fill: cover
                            radius: Theme.rMd
                            color: "transparent"
                            border.width: 2
                            border.color: card.selected ? Theme.accent : (hover.hovered ? Theme.alpha(Theme.accent, 0.6) : "transparent")
                        }
                        Rectangle {   // сайт
                            x: Theme.s1 + 2; y: Theme.s1 + 2
                            height: 20
                            width: siteTxt.implicitWidth + Theme.s2 * 2
                            radius: 10
                            color: Theme.alpha(Theme.sunken, 0.86)
                            Text {
                                id: siteTxt
                                anchors.centerIn: parent
                                text: card.modelData.siteLabel
                                color: Theme.text
                                font.family: Theme.uiFont
                                font.pixelSize: 11
                                font.weight: Font.DemiBold
                            }
                        }
                        Text {
                            id: titleTxt
                            y: cover.height + Theme.s2
                            width: parent.width
                            text: card.modelData.title
                            textFormat: Text.PlainText
                            maximumLineCount: 2
                            wrapMode: Text.WordWrap
                            elide: Text.ElideRight
                            color: card.selected ? Theme.accent : Theme.text
                            font.family: Theme.uiFont
                            font.pixelSize: Theme.fsSmall
                            font.weight: Font.DemiBold
                        }
                        Text {
                            anchors.top: titleTxt.bottom
                            anchors.topMargin: 2
                            width: parent.width
                            text: card.modelData.subtitle || ""
                            textFormat: Text.PlainText
                            elide: Text.ElideRight
                            color: Theme.textDim
                            font.family: Theme.uiFont
                            font.pixelSize: Theme.fsCaption
                        }
                        HoverHandler { id: hover; cursorShape: Qt.PointingHandCursor }
                        TapHandler { onTapped: root.pick(card.modelData) }
                    }
                }
            }

            Field {
                id: urlField
                width: parent.width
                label: "Ссылка на мангу"
                placeholder: "https://mangalib.me/ru/manga/…"
                showPaste: true
                onTextChanged: {
                    var r = root.dl.detect(text)
                    root.detectedSite = r.site
                    root.detectedDomain = r.domain
                    if (r.site !== "") {
                        var i = root.siteValues.indexOf(r.site)
                        if (i >= 0 && i !== root.siteIndex) { root.siteIndex = i }
                        root.detectedHint = "Определён сайт: " + root.siteLabels[Math.max(0, i)]
                    } else root.detectedHint = ""
                    // Список глав относится к прежней ссылке — сбрасываем его и отметки.
                    if (root.dl.chapterListUrl !== "" && text.trim() !== root.dl.chapterListUrl) {
                        root.dl.clearChapters()
                        root.picked = ({})
                        root.lastPicked = -1
                    }
                }
                help: root.detectedHint
                error: !text.trim() || root.linkValid ? ""
                     : root.detectedSite ? "Выберите сайт " + root.detectedSite + " или измените ссылку."
                     : "Нужна ссылка на мангу с одного из сайтов ниже."
            }

            Column {
                width: parent.width
                spacing: Theme.s2
                Item {
                    width: parent.width
                    height: linkRow.implicitHeight
                    Text {
                        anchors.verticalCenter: parent.verticalCenter
                        text: "Сайт"
                        color: Theme.text
                        font.family: Theme.uiFont
                        font.pixelSize: Theme.fsSmall
                        font.weight: Font.DemiBold
                    }
                    Row {
                        id: linkRow
                        anchors.right: parent.right
                        Repeater {
                            model: root.site === "Com-X.life" ? [] : root.dl.siteLinks(root.site)
                            AppButton {
                                required property var modelData
                                objectName: "siteLink"
                                text: modelData.label
                                icon: "external"
                                compact: true
                                variant: "ghost"
                                onClicked: Qt.openUrlExternally(modelData.url)
                            }
                        }
                        AppButton {
                            objectName: "comxOpenTitle"
                            visible: root.site === "Com-X.life"
                            readonly property string bookLink: root.dl.comxBookLink(urlField.text)
                            text: bookLink ? "Открыть серию в браузере" : "Открыть Com-X в браузере"
                            icon: "external"
                            variant: "ghost"
                            compact: true
                            onClicked: Qt.openUrlExternally(bookLink || "https://com-x.life/")
                        }
                        AppButton {
                            objectName: "comxImportBook"
                            visible: root.site === "Com-X.life"
                            text: "Добавить CBZ или PDF"
                            icon: "upload"
                            variant: "secondary"
                            compact: true
                            enabled: !root.dl.authBusy && !root.dl.running
                            onClicked: root.dl.importComxBook()
                        }
                    }
                }
                Segmented {
                    width: parent.width
                    stretch: true
                    model: root.siteLabels.map(function (l) { return { label: l } })
                    currentIndex: root.siteIndex
                    onActivated: (i) => root.siteIndex = i
                }
                Segmented {
                    visible: root.isGroup && !root.linkValid
                    width: parent.width
                    stretch: true
                    model: root.groupHosts.map(function(host) {
                        var names = { "a.zazaza.me": "ReadManga", "1.seimanga.me": "SeiManga",
                                      "1.selfmanga.live": "SelfManga", "2.mintmanga.one": "MintManga",
                                      "web.usagi.one": "Usagi" }
                        return { label: names[host] || host }
                    })
                    currentIndex: root.groupIndex
                    onActivated: (i) => root.groupIndex = i
                }
            }

            // статус входа
            Rectangle {
                width: parent.width
                height: authRow.implicitHeight + Theme.s4 * 2
                radius: Theme.rMd
                color: Theme.card
                border.width: 1
                border.color: Theme.hairline
                readonly property var st: root.dl.authStatus
                readonly property color tone: st.kind === "ok" ? Theme.success : st.kind === "error" ? Theme.danger
                                            : st.kind === "warn" ? Theme.warning : Theme.info
                Row {
                    id: authRow
                    x: Theme.s4
                    y: Theme.s4
                    width: parent.width - Theme.s4 * 2
                    spacing: Theme.s3
                    Icon {
                        anchors.verticalCenter: parent.verticalCenter
                        name: parent.parent.st.kind === "ok" ? "check" : parent.parent.st.kind === "info" ? "info" : "warning"
                        size: 20; stroke: 2; color: parent.parent.tone
                    }
                    Text {
                        width: parent.width - 20 - authButtons.width - Theme.s3 * 2
                        anchors.verticalCenter: parent.verticalCenter
                        text: parent.parent.st.text || ""
                        wrapMode: Text.WordWrap
                        color: Theme.text
                        font.family: Theme.uiFont
                        font.pixelSize: Theme.fsSmall
                        lineHeight: 1.3
                    }
                    Row {
                        id: authButtons
                        enabled: !root.dl.running
                        anchors.verticalCenter: parent.verticalCenter
                        spacing: Theme.s2
                        AppButton {
                            objectName: "loginWithEdge"
                            visible: root.site !== "Com-X.life" || !root.dl.hasComxWebView()
                            compact: true
                            variant: "ghost"
                            text: "Войти через Edge"
                            enabled: !root.dl.authBusy
                            onClicked: root.dl.startAuth(root.site, root.domain, true)
                        }
                        AppButton {
                            compact: true
                            text: root.dl.authStatus.button || "Войти в аккаунт"
                            busy: root.dl.authBusy
                            onClicked: root.dl.startAuth(root.site, root.domain)
                        }
                    }
                }
            }

            Text {
                visible: root.site === "Com-X.life"
                width: parent.width
                text: root.dl.hasComxWebView()
                    ? "У читалки отдельный профиль Com-X. Войдите в нём один раз. Готовую книгу с сайта можно добавить кнопкой «Добавить CBZ или PDF»."
                    : "Скачали книгу на вкладке «Главы» сайта? Добавьте её кнопкой «Добавить CBZ или PDF»."
                color: Theme.textDim
                wrapMode: Text.WordWrap
                font.family: Theme.uiFont
                font.pixelSize: Theme.fsSmall
            }

            Row {
                visible: root.isGroup
                spacing: Theme.s2
                AppButton {
                    text: "Импортировать куки из файла"
                    enabled: !root.dl.running && !root.dl.authBusy
                    icon: "upload"
                    variant: "ghost"
                    compact: true
                    onClicked: root.dl.importCookies(root.domain)
                }
                Text {
                    anchors.verticalCenter: parent.verticalCenter
                    text: root.domain !== "" ? "для " + root.domain : "сначала вставьте ссылку"
                    color: Theme.textDim
                    font.family: Theme.uiFont
                    font.pixelSize: Theme.fsSmall
                }
            }

            // выбор глав
            Column {
                id: chapterSection
                width: parent.width
                spacing: Theme.s2
                Text { text: "Главы"; color: Theme.text; font.family: Theme.uiFont; font.pixelSize: Theme.fsSmall; font.weight: Font.DemiBold }
                Segmented {
                    width: parent.width
                    stretch: true
                    model: [{ label: "Все" }, { label: "Одна глава" }, { label: "Диапазон" }, { label: "Выбрать", icon: "list" }]
                    currentIndex: Math.max(0, root.chapterModes.indexOf(root.chapterMode))
                    onActivated: (i) => {
                        root.chapterMode = root.chapterModes[i]
                        if (root.chapterMode === "pick" && !root.listFresh && !root.dl.chapterListBusy
                                && root.linkValid)
                            root.loadChapters()
                        Qt.callLater(root.revealChapters)
                    }
                }

                Field {
                    id: oneField
                    visible: root.chapterMode === "one"
                    width: Math.min(parent.width, 260)
                    label: "Номер главы"
                    placeholder: "например, 12 или 7.5"
                }

                Row {
                    visible: root.chapterMode === "range"
                    width: parent.width
                    spacing: Theme.s3
                    Field {
                        id: fromField
                        width: (parent.width - Theme.s3) / 2
                        label: "С главы"
                        placeholder: "с первой"
                    }
                    Field {
                        id: toField
                        width: (parent.width - Theme.s3) / 2
                        label: "По главу"
                        placeholder: "до последней"
                    }
                }

                Column {
                    visible: root.chapterMode === "pick"
                    width: parent.width
                    spacing: Theme.s2

                    Row {
                        width: parent.width
                        spacing: Theme.s2
                        AppButton {
                            compact: true
                            icon: "refresh"
                            text: root.listFresh ? "Обновить список" : "Загрузить список глав"
                            busy: root.dl.chapterListBusy
                            enabled: root.linkValid && !root.dl.chapterListBusy
                            onClicked: root.loadChapters()
                        }
                        AppButton {
                            visible: root.listFresh && root.chapters.length > 0
                            compact: true
                            variant: "ghost"
                            text: "Отметить все"
                            onClicked: root.setAll(true)
                        }
                        AppButton {
                            visible: root.listFresh && root.pickedCount > 0
                            compact: true
                            variant: "ghost"
                            text: "Снять все"
                            onClicked: root.setAll(false)
                        }
                    }

                    Text {
                        width: parent.width
                        wrapMode: Text.WordWrap
                        color: Theme.textDim
                        font.family: Theme.uiFont
                        font.pixelSize: Theme.fsCaption
                        text: urlField.text.trim() === "" ? "Сначала выберите мангу в поиске или вставьте ссылку."
                            : root.listFresh && root.chapters.length > 0 && !root.dl.chapterListBusy
                              ? "Отмечено: " + root.pickedCount + " из " + root.chapters.length
                                + ". Shift+клик отмечает все главы между двумя кликами."
                            : root.dl.chapterListNote
                    }

                    Rectangle {
                        visible: root.listFresh && root.chapters.length > 0
                        width: parent.width
                        height: Math.min(264, root.maxBodyHeight - 155, chapterView.contentHeight + 8)
                        radius: Theme.rMd
                        color: Theme.card
                        border.width: 1
                        border.color: Theme.hairline

                        ListView {
                            id: chapterView
                            anchors.fill: parent
                            anchors.margins: 4
                            clip: true
                            boundsBehavior: Flickable.StopAtBounds
                            model: root.listFresh ? root.chapters : []
                            C.ScrollBar.vertical: AppScrollBar {}
                            delegate: Rectangle {
                                id: chRow
                                required property var modelData
                                required property int index
                                readonly property bool on: root.picked[modelData.key] === true
                                width: ListView.view.width
                                height: 32
                                radius: Theme.rSm
                                color: area.containsMouse ? Theme.alpha(Theme.accent, 0.08) : "transparent"
                                Accessible.role: Accessible.CheckBox
                                Accessible.name: modelData.label
                                Accessible.checked: on
                                Accessible.onToggleAction: root.toggleChapter(chRow.index, false)

                                Rectangle {
                                    id: box
                                    x: Theme.s2
                                    anchors.verticalCenter: parent.verticalCenter
                                    width: 18; height: 18
                                    radius: 4
                                    color: chRow.on ? Theme.accent : "transparent"
                                    border.width: chRow.on ? 0 : 1.5
                                    border.color: Theme.controlBorder
                                    Icon {
                                        anchors.centerIn: parent
                                        visible: chRow.on
                                        name: "check"
                                        size: 14; stroke: 2.5
                                        color: Theme.ink
                                    }
                                }
                                Text {
                                    x: box.x + box.width + Theme.s3
                                    width: parent.width - x - Theme.s3
                                    anchors.verticalCenter: parent.verticalCenter
                                    text: chRow.modelData.label
                                    textFormat: Text.PlainText
                                    elide: Text.ElideRight
                                    color: chRow.on ? Theme.text : Theme.textDim
                                    font.family: Theme.uiFont
                                    font.pixelSize: Theme.fsSmall
                                }
                                MouseArea {
                                    id: area
                                    anchors.fill: parent
                                    hoverEnabled: true
                                    cursorShape: Qt.PointingHandCursor
                                    onClicked: (mouse) => root.toggleChapter(chRow.index, (mouse.modifiers & Qt.ShiftModifier) !== 0)
                                }
                            }
                        }
                    }
                }

                Text {
                    visible: root.chapterMode !== "pick"
                    width: parent.width
                    wrapMode: Text.WordWrap
                    color: Theme.textDim
                    font.family: Theme.uiFont
                    font.pixelSize: Theme.fsCaption
                    text: root.chapterMode === "one" ? "Скачается только глава с этим номером (если она есть в нескольких томах — из каждого)."
                        : root.chapterMode === "range" ? "Обе границы включаются. Пустое поле — без ограничения с этой стороны."
                        : "Скачиваются все главы манги."
                }
            }

            Column {
                width: parent.width
                spacing: Theme.s2
                Text { text: "Формат сохранения"; color: Theme.text; font.family: Theme.uiFont; font.pixelSize: Theme.fsSmall; font.weight: Font.DemiBold }
                Segmented {
                    width: parent.width
                    stretch: true
                    model: [{ label: "CBZ", icon: "library" }, { label: "Папки", icon: "folder" },
                            { label: "EPUB", icon: "book" }, { label: "PDF", icon: "file" }]
                    currentIndex: Math.max(0, root.formatValues.indexOf(root.formatValue))
                    onActivated: (i) => root.formatValue = root.formatValues[i]
                }
                Text {
                    width: parent.width
                    wrapMode: Text.WordWrap
                    color: Theme.textDim
                    font.family: Theme.uiFont
                    font.pixelSize: Theme.fsCaption
                    text: root.formatValue === "EPUB" ? "Выбранные главы войдут в одну книгу EPUB с оглавлением."
                        : root.formatValue === "PDF" ? "Один PDF с закладками по главам. Каждая картинка займёт отдельную страницу."
                        : root.formatValue === "CBZ (архив)" ? "Главы сохранятся в архиве CBZ. Остальные главы в архиве останутся на месте."
                        : "Каждая глава — отдельная папка с картинками."
                }
            }
        }
    }

    // ------------------------------------------------ очередь
    Column {
        visible: root.showingQueue
        height: visible ? implicitHeight : 0
        width: parent.width
        spacing: Theme.s3
        Rectangle {
            id: activeCard
            width: parent.width
            visible: root.dl.running
            height: visible ? activeBody.implicitHeight + 2 * Theme.s3 : 0
            radius: Theme.rMd
            color: Theme.card
            border.color: Theme.hairline
            Column {
                id: activeBody
                x: Theme.s3; y: Theme.s3
                width: parent.width - Theme.s3 * 2
                spacing: Theme.s2
                Text {
                    width: parent.width
                    text: root.dl.currentJob.name || "Импорт книги"
                    textFormat: Text.PlainText
                    elide: Text.ElideMiddle
                    color: Theme.text
                    font.family: Theme.uiFont
                    font.pixelSize: Theme.fsBody
                    font.weight: Font.DemiBold
                }
                Text {
                    visible: text !== ""
                    width: parent.width
                    text: root.dl.currentJob.details || ""
                    textFormat: Text.PlainText
                    elide: Text.ElideRight
                    color: Theme.textDim
                    font.family: Theme.uiFont
                    font.pixelSize: Theme.fsSmall
                }
                Row {
                    width: parent.width
                    Text {
                        width: parent.width - 60
                        text: root.dl.statusText
                        textFormat: Text.PlainText
                        elide: Text.ElideRight
                        color: Theme.text
                        font.family: Theme.uiFont
                        font.pixelSize: Theme.fsSmall
                    }
                    Text {
                        width: 60
                        horizontalAlignment: Text.AlignRight
                        text: root.dl.percent + "%"
                        color: Theme.text
                        font.family: Theme.uiFont
                        font.pixelSize: Theme.fsSmall
                        font.weight: Font.DemiBold
                    }
                }
                Meter { width: parent.width; value: root.dl.percent / 100; thickness: 6 }
                Text {
                    visible: text !== ""
                    width: parent.width
                    text: root.dl.chapterText
                    textFormat: Text.PlainText
                    elide: Text.ElideRight
                    color: Theme.textDim
                    font.family: Theme.uiFont
                    font.pixelSize: Theme.fsCaption
                }
            }
        }
        Row {
            id: queueBar
            width: parent.width
            spacing: Theme.s2
            Text {
                anchors.verticalCenter: parent.verticalCenter
                width: parent.width - pauseQueue.width - clearQueue.width - Theme.s2 * 2
                text: (root.dl.queuePaused ? "Пауза  ·  " : "") + "Ожидают: " + root.waiting
                      + (root.failedCount ? "  ·  Ошибок: " + root.failedCount : "")
                color: root.dl.queuePaused ? Theme.warning : Theme.text
                elide: Text.ElideRight
                font.family: Theme.uiFont
                font.pixelSize: Theme.fsSmall
                font.weight: Font.DemiBold
            }
            AppButton {
                id: pauseQueue
                objectName: "pauseQueue"
                compact: true
                enabled: root.dl.queuePaused || root.dl.running || root.waiting > 0
                text: root.dl.queuePaused ? "Продолжить очередь" : "Пауза после текущей"
                onClicked: root.dl.setQueuePaused(!root.dl.queuePaused)
            }
            AppButton {
                id: clearQueue
                objectName: "clearQueue"
                compact: true
                text: "Очистить список"
                variant: "ghost"
                enabled: root.dl.queueItems.length > 0
                onClicked: root.dl.clearQueue()
            }
        }
        ListView {
            id: jobs
            objectName: "queuedJobs"
            width: parent.width
            height: Math.max(0, Math.min(contentHeight, root.maxBodyHeight - activeCard.height - queueBar.height - Theme.s3 * 2))
            visible: count > 0
            clip: true
            boundsBehavior: Flickable.StopAtBounds
            spacing: Theme.s2
            model: root.dl.queueItems
            C.ScrollBar.vertical: AppScrollBar {}
            delegate: Rectangle {
                id: entry
                required property var modelData
                readonly property bool failed: !!modelData.error
                width: jobs.width - (jobs.contentHeight > jobs.height ? Theme.s4 : 0)
                height: entryText.implicitHeight + Theme.s3 * 2
                radius: Theme.rMd
                color: Theme.card
                border.color: Theme.hairline
                Column {
                    id: entryText
                    x: Theme.s3; y: Theme.s3
                    width: entry.width - rowActions.width - Theme.s3 * 3
                    spacing: Theme.s1
                    Text {
                        width: parent.width
                        text: entry.modelData.name
                        textFormat: Text.PlainText
                        elide: Text.ElideMiddle
                        color: Theme.text
                        font.family: Theme.uiFont
                        font.pixelSize: Theme.fsSmall
                        font.weight: Font.DemiBold
                    }
                    Text {
                        width: parent.width
                        text: entry.modelData.details
                        textFormat: Text.PlainText
                        elide: Text.ElideRight
                        color: Theme.textDim
                        font.family: Theme.uiFont
                        font.pixelSize: Theme.fsCaption
                    }
                    Text {
                        visible: entry.failed
                        width: parent.width
                        text: entry.modelData.error
                        textFormat: Text.PlainText
                        wrapMode: Text.Wrap
                        maximumLineCount: 3
                        elide: Text.ElideRight
                        color: Theme.danger
                        font.family: Theme.uiFont
                        font.pixelSize: Theme.fsCaption
                        C.ToolTip.visible: truncated && errorHover.hovered
                        C.ToolTip.text: text
                        HoverHandler { id: errorHover }
                    }
                }
                Row {
                    id: rowActions
                    spacing: Theme.s1
                    anchors.verticalCenter: parent.verticalCenter
                    anchors.right: parent.right
                    anchors.rightMargin: Theme.s2
                    AppButton {
                        objectName: "retryQueued"
                        visible: entry.failed
                        compact: true
                        text: "Повторить"
                        icon: "refresh"
                        onClicked: root.dl.retryQueued(entry.modelData.id)
                    }
                    IconButton {
                        objectName: "removeQueued"
                        width: 32; height: 32
                        icon: "trash"
                        tip: "Убрать из списка"
                        onClicked: root.dl.removeQueued(entry.modelData.id)
                    }
                }
            }
        }
    }

    footer: [
        AppButton {
            text: root.hasQueue ? "Скрыть" : "Закрыть"
            variant: "ghost"
            onClicked: root.close()
        },
        AppButton {
            objectName: "showQueue"
            visible: !root.showingQueue && root.hasQueue
            text: "К очереди (" + (root.waiting + (root.dl.running ? 1 : 0)) + ")"
            icon: "list"
            onClicked: root.showingQueue = true
        },
        AppButton {
            objectName: "startDownload"
            visible: !root.showingQueue
            text: root.dl.running || root.dl.queuePaused ? "Добавить в очередь" : "Скачать"
            icon: root.dl.running || root.dl.queuePaused ? "plus" : "download"
            variant: "primary"
            enabled: root.linkValid && !root.dl.authBusy && !root.dl.stopping
                && (root.chapterMode !== "pick" || (root.listFresh && root.pickedCount > 0))
            onClicked: {
                if (root.dl.start(root.site, urlField.text, root.formatValue, root.selection()))
                    root.showingQueue = true
            }
        },
        AppButton {
            objectName: "cancelCurrent"
            visible: root.showingQueue && root.dl.running
            busy: root.dl.stopping
            text: busy ? "Останавливаю…" : "Отменить текущую"
            variant: "danger"
            onClicked: root.dl.cancel()
        },
        AppButton {
            objectName: "addAnother"
            visible: root.showingQueue
            text: "Добавить ещё"
            icon: "plus"
            variant: "primary"
            onClicked: root.showForm()
        }
    ]
}
