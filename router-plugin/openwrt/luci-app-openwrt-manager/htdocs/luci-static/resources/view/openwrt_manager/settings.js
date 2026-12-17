'use strict';
'require view';
'require form';
'require uci';
'require rpc';
'require ui';

var callStatus = rpc.declare({ object: 'openwrt_manager', method: 'status', expect: {} });
var callLogs = rpc.declare({ object: 'openwrt_manager', method: 'logs', params: [ 'lines' ], expect: {} });
var callRestart = rpc.declare({ object: 'openwrt_manager', method: 'restart', expect: {} });

function dot(ok) {
	return E('span', {
		style: 'display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:6px;background:' +
			(ok ? '#2e7d32' : '#c62828')
	});
}

function row(label, value) {
	return E('tr', {}, [
		E('td', { style: 'padding:3px 14px 3px 0;color:#666;white-space:nowrap' }, label),
		E('td', { style: 'padding:3px 0' }, value || '—')
	]);
}

return view.extend({
	load: function() {
		return Promise.all([
			uci.load('openwrt_manager'),
			L.resolveDefault(callStatus(), { ok: false, running: false, error: 'RPC 无响应' })
		]);
	},

	renderStatus: function(st) {
		var self = this;
		if (!st)
			st = {};

		var actions = (st.recent_actions || []).slice().reverse();
		var actionRows = actions.map(function(a) {
			var detail = '';
			if (a.params && Object.keys(a.params).length)
				detail += JSON.stringify(a.params);
			if (a.error)
				detail += (detail ? ' / ' : '') + a.error;
			return E('tr', {}, [
				E('td', { style: 'padding:3px 10px 3px 0' }, a.time || '—'),
				E('td', { style: 'padding:3px 10px 3px 0' }, (a.action || '—') + (a.dry_run ? ' (dry-run)' : '')),
				E('td', { style: 'padding:3px 10px 3px 0' }, a.ok ? _('成功') : _('失败')),
				E('td', { style: 'padding:3px 10px 3px 0' }, (a.took_ms || 0) + ' ms'),
				E('td', { style: 'padding:3px 0;font-size:12px;color:#666;word-break:break-all' }, detail || '—')
			]);
		});

		return E('div', { 'class': 'cbi-section' }, [
			E('h3', {}, _('运行状态')),
			E('table', { 'class': 'table' }, [
				E('tr', {}, [
					E('td', { style: 'padding:3px 14px 3px 0;color:#666' }, _('服务')),
					E('td', { style: 'padding:3px 0' }, [ dot(st.running), st.running ? _('运行中') : _('未运行') ])
				]),
				row(_('版本'), st.version),
				row(_('监听地址'), st.listen),
				row(_('访问令牌'), st.token_set ? _('已配置') : _('未配置（NAS 无法读取状态）')),
				row(_('写操作'), st.allow_write ? _('允许') : _('禁止')),
				row(_('进程 PID'), st.pid ? String(st.pid) : ''),
				st.error ? row(_('错误'), st.error) : ''
			]),
			E('h4', { style: 'margin-top:14px' }, _('最近操作')),
			actionRows.length
				? E('table', { 'class': 'table' }, actionRows)
				: E('p', { 'class': 'cbi-section-descr' }, _('暂无操作记录。')),
			E('div', { style: 'margin-top:12px;display:flex;gap:8px;flex-wrap:wrap' }, [
				E('button', {
					'class': 'btn cbi-button cbi-button-apply',
					click: ui.createHandlerFn(self, function() {
						return callRestart().then(function() {
							ui.addNotification(null, E('p', {}, _('代理已重启')), 'info');
							setTimeout(function() { location.reload(); }, 1200);
						}).catch(function(err) {
							ui.addNotification(null, E('p', {}, _('重启失败：') + err), 'error');
						});
					})
				}, _('重启代理')),
				E('button', {
					'class': 'btn cbi-button',
					click: ui.createHandlerFn(self, function() {
						ui.showModal(_('运行日志'), [
							E('p', { 'class': 'spinning' }, _('读取日志…'))
						]);
						return callLogs(200).then(function(res) {
							ui.hideModal();
							var lines = (res && res.lines) || [];
							ui.showModal(_('运行日志'), [
								E('pre', { style: 'white-space:pre-wrap;max-height:60vh;overflow:auto;font-size:12px' },
									lines.length ? lines.join('\n') : _('暂无日志')),
								E('div', { 'class': 'right' }, E('button', { 'class': 'btn', click: ui.hideModal }, _('关闭')))
							]);
						}).catch(function(err) {
							ui.hideModal();
							ui.addNotification(null, E('p', {}, _('读取日志失败：') + err), 'error');
						});
					})
				}, _('查看日志')),
				E('button', {
					'class': 'btn cbi-button',
					click: function() { location.reload(); }
				}, _('刷新状态'))
			])
		]);
	},

	render: function(data) {
		var self = this;
		var st = data[1];

		var m = new form.Map('openwrt_manager', _('QWRT管理器代理'),
			_('OpenWRT / QWRT 路由器侧代理插件：向飞牛 NAS 上的「QWRT管理器」提供系统、CPU、内存、PPE0/PPE1、连接数、各网口速率与流量、WiFi 与终端数据，并接收重启、Wi-Fi 设置、唤醒和配置备份等操作。纯静态 Go 二进制，无额外运行时依赖。'));

		var s = m.section(form.NamedSection, 'main', 'manager', _('代理设置'));
		s.anonymous = false;

		var o = s.option(form.Flag, 'enabled', _('启用代理服务'));
		o.default = '1';
		o.rmempty = false;
		o.description = _('关闭后开机不会启动，等同禁用服务。');

		o = s.option(form.Value, 'listen', _('监听地址'));
		o.placeholder = '0.0.0.0:8898';
		o.rmempty = false;
		o.description = _('监听在路由器 LAN 侧（默认 0.0.0.0:8898），仅建议在可信局域网内使用，并保持令牌开启。');
		o.validate = function(section, value) {
			value = (value || '').trim();
			if (!/^[0-9A-Za-z_.\-:]+$/.test(value) || value.indexOf(':') < 0)
				return _('格式示例：0.0.0.0:8898');
			return true;
		};

		o = s.option(form.Value, 'token', _('访问令牌'));
		o.password = true;
		o.rmempty = false;
		o.description = _('NAS 端需填写同一令牌（X-Agent-Token）。令牌为空时代理会拒绝所有状态/动作请求。修改后保存并应用，NAS 端同步更新即可。');
		o.validate = function(section, value) {
			value = (value || '').trim();
			if (!value)
				return _('请填写访问令牌（建议 32 位随机字符）');
			if (!/^[A-Za-z0-9_\-]+$/.test(value))
				return _('令牌只能包含字母、数字、下划线和连字符');
			return true;
		};

		o = s.option(form.Flag, 'allow_write', _('允许写操作'));
		o.default = '1';
		o.rmempty = false;
		o.description = _('允许来自 NAS 的重启、修改 Wi-Fi、Wi-Fi 重载、网络唤醒等操作；关闭后仅可读取与备份。');

		o = s.option(form.Value, 'log_limit', _('日志保留行数'));
		o.datatype = 'uinteger';
		o.placeholder = '200';
		o.description = _('供 LuCI「查看日志」读取的最近日志行数。');

		o = s.option(form.Flag, 'firewall_auto', _('启动时自动放行防火墙'));
		o.default = '1';
		o.rmempty = false;
		o.description = _('开启后插件启动时会自动在 OpenWrt 防火墙创建 TCP 8898 放行规则，并随配置更新；关闭时会清理本插件创建的规则。');

		o = s.option(form.Value, 'firewall_whitelist', _('防火墙来源白名单'));
		o.placeholder = _('留空表示放行 0.0.0.0/0');
		o.rmempty = false;
		o.description = _('可选，填 IP 或 CIDR，多个用逗号分隔（如 10.5.4.70,192.168.1.0/24）。留空表示放行所有来源（0.0.0.0/0）；填写后只放行白名单来源，同时 HTTP 接口也只接受这些来源。');
		o.validate = function(section, value) {
			value = (value || '').trim();
			if (!value)
				return true;
			var items = value.split(/[,\s]+/).filter(Boolean);
			for (var i = 0; i < items.length; i++) {
				var item = items[i];
				if (item === '*' || item === '0.0.0.0/0')
					continue;
				var m = item.match(/^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?:\/(\d{1,2}))?$/);
				if (!m)
					return _('白名单格式示例：10.5.4.70,192.168.1.0/24');
				for (var j = 1; j <= 4; j++)
					if (parseInt(m[j], 10) > 255)
						return _('白名单 IP 无效：') + item;
				if (m[5] !== undefined && parseInt(m[5], 10) > 32)
					return _('白名单 CIDR 掩码无效：') + item;
			}
			return true;
		};

		var formNode = m.render();
		return Promise.resolve(formNode).then(function(node) {
			return E('div', {}, [ self.renderStatus(st), node ]);
		});
	}
});