import {useState} from 'react';
import {Button, Form, Input} from 'antd';
import {api} from './api';
import {ErrorBox} from './shared';

export function KeyBinding({alias, requireAccount = false, onSaved}: {
  alias?: string; requireAccount?: boolean; onSaved: (profile: string) => Promise<void>;
}) {
  const [form] = Form.useForm();
  const [busy, setBusy] = useState(false), [error, setError] = useState('');
  return <Form form={form} layout="vertical" initialValues={{alias}} disabled={busy} onFinish={async values => {
    setBusy(true);
    setError('');
    try {
      if (!values.expected_account_id) delete values.expected_account_id;
      await api(alias ? '/key-accounts/' + encodeURIComponent(alias) : '/key-accounts', {
        method: alias ? 'PUT' : 'POST', body: JSON.stringify(values),
      });
      form.resetFields();
      await onSaved(values.alias);
    } catch (e) {setError(String(e));} finally {setBusy(false);}
  }}>
    <Form.Item name="alias" label="账户别名" rules={[{required: true}]}><Input disabled={!!alias}/></Form.Item>
    <Form.Item name="expected_account_id" label="预期 AWS 账户 ID" rules={[
      {required: requireAccount}, {pattern: /^[0-9]{12}$/, message: '请输入 12 位账户 ID'},
    ]}><Input maxLength={12}/></Form.Item>
    <Form.Item name="access_key_id" label="Access Key ID" rules={[{required: true}]}><Input autoComplete="off"/></Form.Item>
    <Form.Item name="secret_access_key" label="Secret Access Key" rules={[{required: true}]}><Input.Password autoComplete="new-password"/></Form.Item>
    <ErrorBox error={error}/>
    <Button loading={busy} type="primary" htmlType="submit">{alias ? '验证并轮换密钥' : '验证并加密保存'}</Button>
  </Form>;
}
