import { Component, inject } from '@angular/core';
import { CommonModule, AsyncPipe } from '@angular/common';
import { RouterModule } from '@angular/router';
import { AuthService } from '../../core/services/auth.service';
import { PushService } from '../../core/services/push.service';

interface MenuItem {
  label: string;
  icon: string;
  route: string;
  adminOnly?: boolean;
}

@Component({
  selector: 'app-sidebar',
  standalone: true,
  imports: [CommonModule, RouterModule, AsyncPipe],
  templateUrl: './sidebar.component.html',
  styleUrl: './sidebar.component.scss'
})
export class SidebarComponent {
  authService = inject(AuthService);
  push = inject(PushService);

  mainMenuItems: MenuItem[] = [
    { label: 'Dashboard',       icon: 'pi pi-objects-column', route: '/dashboard' },
    { label: 'Strategies',      icon: 'pi pi-chart-bar',      route: '/strategies' },
    { label: 'Broker Accounts', icon: 'pi pi-building',       route: '/broker-accounts' },
    { label: 'P&L Report',      icon: 'pi pi-percentage',     route: '/pnl' },
    { label: 'Seasonality',     icon: 'pi pi-calendar',       route: '/seasonality' },
    { label: 'Trade Scanner',   icon: 'pi pi-search',         route: '/trade-scanner' },
    { label: 'Profile',         icon: 'pi pi-user',           route: '/profile' },
  ];

  adminMenuItems: MenuItem[] = [
    { label: 'Control Center',      icon: 'pi pi-th-large',       route: '/admin/control-center', adminOnly: true },
    { label: 'Users',               icon: 'pi pi-users',          route: '/admin/users',       adminOnly: true },
    { label: 'Market Data',         icon: 'pi pi-wifi',           route: '/admin/market-data', adminOnly: true },
    { label: 'IP Pool',             icon: 'pi pi-globe',          route: '/admin/ip-pool',     adminOnly: true },
    { label: 'Strategy Management', icon: 'pi pi-sliders-h',      route: '/admin/strategies',  adminOnly: true },
    { label: 'Activity Monitor',    icon: 'pi pi-desktop',        route: '/admin/activity',    adminOnly: true },
    { label: 'Seasonality Data',    icon: 'pi pi-database',       route: '/admin/seasonality', adminOnly: true },
  ];
}
