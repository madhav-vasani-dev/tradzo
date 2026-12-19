import { Injectable, inject } from '@angular/core';
import { AdminService } from './admin.service';
import { IpPoolEntry, IpPoolOverview, IpTest } from '../../models/ip-pool.model';

/** Admin IP pool: dedicated static IPs per client (backend /admin/ip-pool). */
@Injectable({ providedIn: 'root' })
export class IpPoolService {
  private admin = inject(AdminService);

  overview(): Promise<IpPoolOverview> { return this.admin.request('/admin/ip-pool'); }

  add(data: { publicIp: string; privateIp: string; allocationId?: string; label?: string; notes?: string }): Promise<IpPoolEntry> {
    return this.admin.request('/admin/ip-pool', 'POST', data);
  }
  update(id: string, data: { label?: string | null; notes?: string | null; allocationId?: string | null }): Promise<IpPoolEntry> {
    return this.admin.request(`/admin/ip-pool/${id}`, 'PATCH', data);
  }
  assign(id: string, uid: string, move = false): Promise<IpPoolEntry> {
    return this.admin.request(`/admin/ip-pool/${id}/assign`, 'POST', { uid, move });
  }
  release(id: string): Promise<IpPoolEntry> { return this.admin.request(`/admin/ip-pool/${id}/release`, 'POST', {}); }
  test(id: string): Promise<IpPoolEntry> { return this.admin.request(`/admin/ip-pool/${id}/test`, 'POST', {}); }
  setDisabled(id: string, disabled: boolean): Promise<IpPoolEntry> {
    return this.admin.request(`/admin/ip-pool/${id}/disable`, 'POST', { disabled });
  }
  remove(id: string): Promise<unknown> { return this.admin.request(`/admin/ip-pool/${id}`, 'DELETE'); }
  testDefault(): Promise<IpTest & { configuredIp: string | null }> {
    return this.admin.request('/admin/ip-pool/test-default', 'POST', {});
  }
}
