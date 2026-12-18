import { Component, inject, OnInit, OnDestroy } from '@angular/core';
import { NavigationEnd, Router, RouterOutlet } from '@angular/router';
import { CommonModule } from '@angular/common';
import { ToastModule } from 'primeng/toast';
import { DrawerModule } from 'primeng/drawer';
import { ButtonModule } from 'primeng/button';
import { MenuModule } from 'primeng/menu';
import { MenuItem } from 'primeng/api';
import { Auth } from '@angular/fire/auth';
import { Subscription } from 'rxjs';
import { SidebarComponent } from './pages/sidebar/sidebar.component';
import { StrategyService } from './core/services/strategy.service';
import { PushService } from './core/services/push.service';
import { PwaInstallPromptComponent } from './shared/components/pwa-install-prompt/pwa-install-prompt.component';

@Component({
  selector: 'app-root',
  imports: [RouterOutlet, ToastModule, CommonModule, DrawerModule, ButtonModule, MenuModule, SidebarComponent, PwaInstallPromptComponent],
  templateUrl: './app.component.html',
  styleUrl: './app.component.scss'
})
export class AppComponent implements OnInit, OnDestroy {
  private router = inject(Router);
  private auth = inject(Auth);
  private strategyService = inject(StrategyService);
  private push = inject(PushService);

  sidebarVisible = false;
  desktopSidebarVisible = true;
  isAuthRoute = false;
  pageTitle = '';
  isPaperTradingMode = false;

  accountMenuItems: MenuItem[] = [];
  private subscriptions = new Subscription();

  ngOnInit(): void {
    this.accountMenuItems = [
      { label: 'View Profile', icon: 'pi pi-user', command: () => this.router.navigate(['/profile']) },
      { label: 'Settings', icon: 'pi pi-cog', command: () => this.router.navigate(['/settings']) },
      { separator: true },
      { label: 'Logout', icon: 'pi pi-sign-out', command: () => this.logout() }
    ];

    this.router.events.subscribe((event) => {
      if (event instanceof NavigationEnd) {
        // Close the phone menu once a page is chosen (it used to stay open over the page).
        this.sidebarVisible = false;
        if (event.url === '/auth' || event.url.startsWith('/auth')) {
          this.isAuthRoute = true;
        } else {
          this.isAuthRoute = false;
        }

        const parts = event.url.split('?')[0].split('#')[0].split('/').filter(Boolean);
        // Admin pages are /admin/<page>: title them by the page, not "Admin".
        const path = parts[0] === 'admin' && parts[1] ? parts[1] : parts[0];
        if (!path) {
          this.pageTitle = 'Dashboard';
        } else {
          const key = parts[0] === 'admin' ? `admin/${parts[1] ?? ''}` : path;
          const named: Record<string, string> = {
            'pnl': 'P&L Report',
            'admin/strategies': 'Strategy Management',
            'admin/activity': 'Activity Monitor',
            'admin/seasonality': 'Seasonality Data',
            'admin/market-data': 'Market Data',
          };
          // Convert kebab-case to Title Case (e.g., "broker-accounts" → "Broker Accounts")
          this.pageTitle = named[key] ?? path
            .split('-')
            .map(word => word.charAt(0).toUpperCase() + word.slice(1))
            .join(' ');
        }
      }
    });

    // Subscribe to global trading mode (paper vs live)
    this.subscriptions.add(
      this.strategyService.getTradingMode().subscribe({
        next: (mode) => {
          this.isPaperTradingMode = !!mode?.paperTrading;
        },
        error: (err) => {
          console.error('Error fetching trading mode settings:', err);
        }
      })
    );
  }

  ngOnDestroy(): void {
    this.subscriptions.unsubscribe();
  }

  toggleSidebar() {
    // Same test as the CSS that shows the desktop sidebar (min-width: 992px). innerWidth was
    // wrong on phones: when a page is wider than the screen, Android Chrome zooms out and
    // innerWidth exceeds 992, so the button toggled the (hidden) desktop sidebar instead of
    // opening the drawer.
    if (typeof window !== 'undefined' && window.matchMedia('(min-width: 992px)').matches) {
      this.desktopSidebarVisible = !this.desktopSidebarVisible;
    } else {
      this.sidebarVisible = !this.sidebarVisible;
    }
  }

  async logout() {
    await this.push.unregisterCurrent();   // stop pushes to this device for the outgoing account
    await this.auth.signOut();
    localStorage.removeItem('sessionExpiry');
    this.router.navigate(['/auth']);
  }
}
